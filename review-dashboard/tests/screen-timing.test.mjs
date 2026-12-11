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

test("Stale Review polls and details keep the state and retry without advancing the ticket", async () => {
  const { h, requests, answer } = reviewHarness();
  try {
    await answer(0, snapshot(1, ["a"]));
    const older = h.current.refresh();
    const stale = h.current.refresh();
    requests[3].resolve({ etag: "stale-poll", value: snapshot(5, []), fresh: false });
    await stale;
    assert.equal(h.current.data.count, 1);
    await answer(2, snapshot(2, ["a", "b"]));
    assert.equal((await older).count, 2);
    await h.advance(399);
    assert.equal(requests.length, 5);
    await h.advance(1);
    assert.equal(requests[5].previous.etag, "poll-2");
    requests[5].resolve({ etag: "fresh-poll", value: snapshot(0, []) });
    await h.settle();
    const staleDetail = h.current.refresh();
    requests[7].resolve({ etag: "other-poll", value: snapshot(5, []) });
    await h.settle();
    requests[8].resolve({ etag: "stale-details", value: snapshot(5, []), fresh: false });
    await staleDetail;
    assert.equal(h.current.data.count, 2);
    requests[6].resolve({ etag: "fresh-details", value: snapshot(0, []) });
    await h.settle();
    assert.equal(h.current.data.count, 0);
    await h.advance(400);
    assert.equal(requests[9].previous.etag, "fresh-poll");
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

test("A Review 304 must match the projection it validates before advancing its ticket", async () => {
  const { h, requests, answer } = reviewHarness();
  try {
    await answer(0, snapshot(2, ["a", "b"]));
    const older = h.current.refresh();
    const newer = h.current.refresh();
    assert.equal(h.current.issued.current, 3);
    await answer(2, snapshot(1, ["b"]));
    await older;
    assert.equal(h.current.readTicket, 2);
    requests[3].resolve(requests[3].previous);
    await h.settle();
    assert.equal(h.current.readTicket, 2, "The old validator does not cover the new details");
    assert.equal(requests[5].path, "review/details");
    requests[5].resolve({ etag: "restored", value: snapshot(2, ["a", "b"]) });
    await newer;
    await h.settle();
    assert.equal(h.current.readTicket, 3);
    assert.deepEqual(
      h.current.data.items.map((item) => item.id),
      ["a", "b"],
    );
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

test("An explicit Review refresh superseded by a newer poll returns the newest snapshot", async () => {
  const { h, requests, answer } = reviewHarness();
  try {
    await answer(0, snapshot(2, ["a", "b"]));
    const older = h.current.refresh();
    const newer = h.current.refresh();
    await answer(3, snapshot(0, []));
    await newer;
    requests[2].resolve(requests[2].previous);
    assert.equal((await older).count, 0);
    await h.settle();
    assert.equal(h.current.data.count, 0);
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
    update(next) {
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

test("A list-only stale reply leaves a confirmed Add rule usable", async () => {
  const match = {
    matches: [{ id: "music", matched_words: ["clover"] }],
    pick_list: false,
    rule_id: "music",
  };
  const g = ruleGuessHarness(match, false);
  let submitted;
  g.composer.save = (body) => {
    submitted = body;
  };
  try {
    g.render();
    await g.h.advance(180);
    g.requests[0].resolve(match);
    await g.h.settle();
    assert.equal(g.choice().props.disabled, false);
    await g.choice().props.onAdd({});
    assert.equal(submitted.stamp, "v1");
  } finally {
    g.h.close();
  }
});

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

test("A one-word suggestion has no primary button, reports no card, and opens its card only when chosen (B-2 N1, N2)", async () => {
  const suggestion = {
    matches: [],
    suggestions: [{ id: "music", description: "Clover music", matched_words: ["clover"] }],
    pick_list: false,
    rule_id: null,
  };
  const g = ruleGuessHarness(suggestion),
    cards = [];
  g.composer.setUsualCard = (value) => cards.push(value);
  const nodes = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(nodes)
        : [node, ...nodes(node.props?.children)];
  try {
    g.render();
    await g.h.advance(180);
    g.requests[0].resolve(suggestion);
    await g.h.settle();
    g.render();
    const aside = g.h.current;
    assert.equal(aside.props.className, "rule-guess rule-suggestion");
    assert.equal(
      nodes(aside).some((n) => /\bprimary\b/.test(n.props?.className || "")),
      false,
      "A suggestion has no primary button",
    );
    assert.equal(
      nodes(aside).some((n) => n.type?.name === "RuleGuessChoice"),
      false,
      "A suggestion never opens the card by itself",
    );
    assert.ok(!cards.includes("fixed"), "No usual card is reported while only a suggestion shows");
    g.button("Show usual payment").props.onClick();
    g.render();
    await g.h.settle();
    assert.ok(
      nodes(g.h.current).some((n) => n.type?.name === "RuleGuessChoice"),
      "Choosing the suggestion opens its card",
    );
    assert.equal(
      cards.at(-1),
      "fixed",
      "The open fixed card is reported to the composer, which steps Continue back",
    );
    g.composer.form = { ...g.composer.form, text: "Clover again" };
    g.render();
    await g.h.advance(180);
    g.requests.at(-1).resolve(suggestion);
    await g.h.settle();
    g.render();
    assert.equal(
      g.h.current.props.className,
      "rule-guess rule-suggestion",
      "Changed words return to the quiet suggestion",
    );
    assert.equal(cards.at(-1), "");
    g.button("Not this").props.onClick();
    g.render();
    assert.deepEqual([...g.composer.form.declined_rules], ["birch", "music"]);
    assert.equal(g.h.current, null);
  } finally {
    g.h.close();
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

for (const correction of [false, true])
  test(`Native Notes survive controlled writeback while a ${correction ? "correction" : "hand addition"} claim reply is held`, async () => {
    const form = {
      entry: { date: "2026-11-02", description: "Fictional lunch", postings: [], notes: [] },
      "new-accounts": [],
      "attachment-names": [],
    };
    const stored = new Map([
        ["ledger-form-fixture-hand-" + "d".repeat(32) + "-form", JSON.stringify(form)],
      ]),
      old = handHarness(undefined, correction, { stored });
    old.h.close();
    const g = handHarness(undefined, correction, { stored }),
      saved = [];
    g.api.handForm = async (_id, _token, proposal) => {
      saved.push(JSON.parse(JSON.stringify(proposal.entry.notes)));
      return {};
    };
    const notes = () =>
      g.nodes().find((n) => n.type === "textarea" && n.props["aria-label"] === "Notes");
    try {
      const input = { value: "Native Notes before the claim reply" },
        event = { target: input, currentTarget: input };
      notes().props.onInputCapture?.(event);
      input.value = ""; // A controlled render writes back before bubbling.
      (notes().props.onInput || notes().props.onChange)(event);
      await g.h.settle();
      const recoveryKey = "ledger-form-fixture-hand-" + "d".repeat(32) + "-form";
      assert.deepEqual(JSON.parse(stored.get(recoveryKey)).entry.notes, []);
      await g.h.advance(0);
      assert.deepEqual(JSON.parse(stored.get(recoveryKey)).entry.notes, [
        "Native Notes before the claim reply",
      ]);
      g.holds.claim[0].resolve({ claim_token: g.calls[0][2], form: g.form, original_form: g.form });
      await g.h.settle();
      await g.h.advance(499);
      assert.equal(saved.length, 0, "The existing autosave waits 500 ms");
      await g.h.advance(1);
      assert.deepEqual(saved, [["Native Notes before the claim reply"]]);
      assert.equal(notes().props.value, "Native Notes before the claim reply");
      const cleared = { value: "" },
        clearEvent = { target: cleared, currentTarget: cleared };
      notes().props.onInputCapture?.(clearEvent);
      (notes().props.onInput || notes().props.onChange)(clearEvent);
      await g.h.settle();
      await g.h.advance(500);
      assert.deepEqual(saved.at(-1), [], "Clearing Notes must not reuse an earlier captured value");
      assert.equal(notes().props.value, "");
    } finally {
      g.h.close();
      old.holds.claim[0].resolve({ claim_token: old.calls[0][2], form: old.form });
      await old.h.settle();
    }
  });

for (const correction of [false, true])
  test(`Notes keep Enter and blank lines in ${correction ? "Edit entry" : "Finish it yourself"}`, async () => {
    const g = handHarness(undefined, correction),
      saved = [];
    g.api.handForm = async (_id, _token, proposal) => {
      saved.push([...proposal.entry.notes]);
      return {};
    };
    const notes = () =>
      g.nodes().find((n) => n.type === "textarea" && n.props["aria-label"] === "Notes");
    const type = async (value) => {
      const event = { currentTarget: { value } };
      notes().props.onInputCapture(event);
      notes().props.onInput(event);
      await g.h.settle();
    };
    try {
      g.holds.claim[0].resolve({ claim_token: g.calls[0][2], form: g.form, original_form: g.form });
      await g.h.settle();
      await type("First line");
      await type("First line\n");
      assert.equal(notes().props.value, "First line\n", "Enter at the end stays visible");
      await type("First line\n\nSecond line\n");
      await g.h.advance(500);
      assert.deepEqual(
        saved,
        [["First line", "", "Second line", ""]],
        "Autosave preserves blank and trailing lines",
      );
      assert.equal(
        notes().props.value,
        "First line\n\nSecond line\n",
        "Autosave leaves the typed lines in place",
      );
    } finally {
      g.h.close();
    }
  });

test("Correction Save notice announces new text in the reserved footer slot without a gap above fields", async () => {
  let writes = [];
  const listeners = new Set(),
    g = handHarness(
      {
        writeSnapshot: () => writes,
        subscribeWrites: (fn) => {
          listeners.add(fn);
          return () => listeners.delete(fn);
        },
      },
      true,
    );
  const notice = () => g.nodes().find((n) => n.props?.id === "cancel-save-unknown");
  try {
    g.holds.claim[0].resolve({ claim_token: "token", form: g.form, original_form: g.form });
    await g.h.settle();
    assert.ok(notice(), "An idle correction retains its empty live region");
    assert.equal(notice().props["aria-live"], "polite");
    assert.equal(notice().props.children, "");
    const sizer = g.nodes().find((n) => n.props?.className === "correction-save-sizer");
    assert.ok(sizer);
    assert.equal(sizer.props["aria-hidden"], true);
    const text = sizer.props.children;
    assert.ok(
      g.nodes().findIndex((n) => n.type === "footer") < g.nodes().indexOf(notice()),
      "The notice follows the footer instead of preceding the fields",
    );
    writes = [
      { path: "entries/entry/corrections/" + g.draft.id, state: "failed", outcomeUnknown: true },
    ];
    listeners.forEach((fn) => fn());
    await g.h.settle();
    assert.equal(notice().props.role, "status");
    assert.equal(notice().props["aria-live"], "polite");
    assert.equal(notice().props.children, text);
    writes = [{ ...writes[0], outcomeUnknown: false }];
    listeners.forEach((fn) => fn());
    await g.h.settle();
    assert.equal(
      notice().props.children,
      "",
      "A known outcome clears the live text, so another unknown result inserts new text",
    );
    assert.equal(
      g.nodes().find((n) => n.props?.className === "correction-save-sizer").props.children,
      text,
    );
  } finally {
    g.h.close();
  }
});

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

test("Confirmed Cancel holds its question and locks the discarded form until acknowledgement", async () => {
  const g = handHarness(undefined, true);
  try {
    g.holds.claim[0].resolve({ claim_token: "token", form: g.form, original_form: g.form });
    await g.h.settle();
    g.nodes()
      .find((n) => n.type === "input" && n.props.value === "Fictional lunch")
      .props.onChange({ target: { value: "Changed lunch" } });
    await g.h.settle();
    g.button("Cancel").props.onClick();
    await g.h.settle();
    g.button("Discard changes").props.onClick();
    await g.h.settle();
    assert.equal(
      g.nodes().find((n) => n.type === "fieldset" && n.props.className === "hand-fields").props
        .disabled,
      true,
    );
    g.nodes()
      .find((n) => n.type === "dialog")
      .props.onClose();
    await g.h.settle();
    assert.ok(g.nodes().some((n) => n.type === "dialog"));
    g.holds.cancel[0].resolve({ cancelled: true });
    await g.h.settle();
    assert.equal(g.done, 1);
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

test("Discard in the hand form’s refusal keeps its claim until the atomic discard is acknowledged", async () => {
  const g = handHarness();
  try {
    g.holds.claim[0].resolve({ claim_token: "t".repeat(64), form: g.form });
    await g.h.settle();
    const submit = g.nodes().find((n) => n.type === "form");
    submit.props.onSubmit({ preventDefault() {} });
    await g.h.settle();
    g.holds.form.at(-1).resolve({
      ok: false,
      checks: [],
      new_accounts: [],
      proposal_hash: "x",
      refusal: { kind: "confirmed_balance" },
    });
    await g.h.settle();
    const discard = () =>
      g.nodes().find((n) => n.type === "button" && n.props.children === "Discard");
    assert.ok(discard(), "The refusal offers Discard");
    discard().props.onClick();
    await g.h.settle();
    assert.equal(discard().props.disabled, true, "Discard is busy while it runs");
    assert.equal(g.button("Keep in Queue").props.disabled, true);
    discard().props.onClick();
    await g.h.settle();
    g.holds.claim[1].resolve({ claim_token: "t".repeat(64), form: g.form });
    await g.h.settle();
    g.holds.form.at(-1).resolve({});
    await g.h.settle();
    g.holds.discard?.[0]?.resolve();
    await g.h.settle();
    assert.equal(g.calls.filter((c) => c[0] === "release").length, 0);
    assert.equal(g.calls.filter((c) => c[0] === "discard").length, 1);
    assert.equal(g.done, 1);
  } finally {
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

test("Statement detail reports an already filed result from a held read once", async () => {
  const changes = [],
    g = statementHarness((s) => changes.push(s)),
    read = deferred();
  const finished = g.session("already_filed", "2026-11-05T10:00:02.000000+00:00");
  g.statementsApi.get = () => read.promise;
  try {
    g.lists[0].resolve(g.list(g.session("reading", "2026-11-05T10:00:01.000000+00:00")));
    await g.h.settle();
    await g.h.advance(1500);
    g.lists[1].resolve({ sessions: [], filed: [], accounts: [] });
    await g.h.settle();
    assert.deepEqual(changes, [], "An omitted row alone does not tell Queue which result arrived");
    read.resolve(finished);
    await g.h.settle();
    assert.deepEqual(changes, [finished]);
    await g.h.advance(1500);
    g.lists[2].resolve({ sessions: [], filed: [], accounts: [] });
    await g.h.settle();
    assert.deepEqual(changes, [finished]);
    assert.equal(g.reloads.count, 0);
  } finally {
    read.resolve(finished);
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

test("A held correction form that arrives after Back is not shown", async () => {
  const held = deferred(),
    marked = {};
  let opened = 0;
  const element = (type, props) => ({ type, props });
  const h = hookHarness(
    "../app/live/correction.tsx",
    {
      "../data": { reloadData: async () => {} },
      "../ui": { dayLabel: (x) => x },
      "./api": {
        api: {
          correctionForm: () => {
            opened++;
            return held.promise;
          },
        },
      },
      "./hand-finish": { default: "hand-finish" },
      "./use-drafts": { draftsChanged() {} },
      "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
    },
    {
      history: { state: {}, replaceState: (state) => Object.assign(marked, state) },
      location: { href: "http://fixture.invalid/expenses/queue/?correct=entry" },
    },
  );
  let back = 0;
  h.render((m) =>
    m.default({
      entryId: "e".repeat(16),
      onBack: () => {
        back++;
      },
    }),
  );
  try {
    assert.equal(marked.agentExpenseEditing, true);
    assert.equal(opened, 1);
    const nodes = (node) =>
      !node || typeof node !== "object"
        ? []
        : Array.isArray(node)
          ? node.flatMap(nodes)
          : [node, ...nodes(node.props?.children)];
    nodes(h.current)
      .find((n) => n.type === "button")
      .props.onClick();
    assert.equal(back, 1);
    h.close();
    held.resolve({ id: "c".repeat(32), files: [], state: "question" });
    await h.settle();
    assert.equal(
      nodes(h.current).some((n) => n.type === "hand-finish"),
      false,
      "No form opens after leaving",
    );
  } finally {
    h.close();
  }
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

test("Leaving a hand form during a shelf retry keeps its claim and shows the shared pending state", async () => {
  let pending = false,
    notify = () => {};
  const g = handHarness({
    writeSnapshot: () =>
      pending ? [{ path: `drafts/${"d".repeat(32)}/hand-add`, state: "saving" }] : [],
    subscribeWrites: (fn) => {
      notify = fn;
      return () => {};
    },
  });
  try {
    g.holds.claim[0].resolve({ claim_token: "t".repeat(64), form: g.form });
    await g.h.settle();
    pending = true;
    notify();
    await g.h.settle();
    assert.ok(g.button("Saving…"));
    assert.equal(g.button("Saving…").props.disabled, true);
    assert.equal(g.button("Back to Queue").props.disabled, false);
    await g.h.advance(500);
    assert.equal(
      g.calls.some((call) => call[0] === "form"),
      false,
      "Autosave does not use a claim that Retry may have consumed",
    );
    g.button("Back to Queue").props.onClick();
    await g.h.settle();
    assert.equal(g.done, 1);
    g.h.close();
    await g.h.settle();
    assert.equal(
      g.calls.some((call) => call[0] === "release"),
      false,
      "Navigation must not release a claim belonging to the queued retry",
    );
  } finally {
    g.h.close();
  }
});

test("Rule editor passes its initiating interaction to the saved snapshot callback, even after Save loses focus", async () => {
  for (const newer of [false, true]) {
    const held = deferred();
    let revision = 0,
      accepted,
      closed = 0;
    const element = (type, props) => ({ type, props }),
      nodes = (node) =>
        !node || typeof node !== "object"
          ? []
          : Array.isArray(node)
            ? node.flatMap(nodes)
            : [node, ...nodes(node.props?.children)];
    const h = hookHarness("../app/rule-editor.tsx", {
      "./review/suggestion-diff": { SuggestionBanner: () => null },
      "./live/interaction": {
        useInteractionSnapshot: (value) => [value, {}, () => {}],
        useActionGuard: () => ({
          begin: () => revision,
          unchanged: (ticket) => ticket === revision,
          interaction: {},
        }),
      },
      "./data": {
        dashboard: {
          meta: {
            accounts: {
              "Assets:Bank:Willow": { kind: "bank", currency: "USD" },
              "Expenses:Classes": {},
            },
            ledger: { defaultCurrency: "USD" },
          },
        },
      },
      "./date-time": { localDate: () => "2026-11-01" },
      "./ui": {
        Dialog: "dialog",
        money: () => "",
        dayLabel: (x) => x,
        monthLong: (x) => x,
        useDocumentScrollLock() {},
      },
      "../scripts/recurring-ui.mjs": {
        complexRule: () => false,
        mainPostings: () => [],
        payer: () => null,
        varyingDetails: () => null,
        ruleDestinations: (accounts) =>
          Object.keys(accounts).filter((a) => a.startsWith("Expenses:")),
      },
      "./account-labels": { accountFieldLabel: (x) => x },
      "./live/rules-api": {
        useRuleOperation: (onSaved) => ({
          busy: false,
          error: "",
          operate: async () => {
            await held.promise;
            await onSaved();
            return true;
          },
        }),
      },
      "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
    });
    try {
      h.render((m) =>
        m.RuleEditor({
          onClose: () => closed++,
          onSaved: (unchanged) => {
            accepted = unchanged?.();
          },
        }),
      );
      const change = (test, value) => {
        nodes(h.current).find(test).props.onChange({ target: { value } });
        h.render();
      };
      change((n) => n.type === "input" && n.props.id === "rule-description", "Fictional rule");
      change((n) => n.type === "input" && n.props.inputMode === "decimal", "12.50");
      change(
        (n) => n.type === "select" && n.props["aria-label"] === "Paying account",
        "Assets:Bank:Willow",
      );
      change(
        (n) => n.type === "select" && n.props["aria-label"] === "Category or investment",
        "Expenses:Classes",
      );
      nodes(h.current)
        .find((n) => n.type === "form")
        .props.onSubmit({ preventDefault() {} });
      await h.settle();
      if (newer) revision++;
      held.resolve({});
      await h.settle();
      assert.equal(accepted, !newer);
      assert.equal(closed, newer ? 0 : 1);
    } finally {
      held.resolve({});
      h.close();
    }
  }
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

test("Background bar or refresh-notice measurements never scroll an older focused input; focus and viewport changes reveal on a controlled frame", () => {
  const frames = new Map(),
    scrolls = [];
  let sequence = 0,
    mutated,
    resized;
  const nav = { getBoundingClientRect: () => ({ height: 64, top: 836 }) },
    bar = { getBoundingClientRect: () => ({ height: 80, top: 756 }) },
    notice = { getBoundingClientRect: () => ({ height: 40, top: 700 }) };
  let bars = [nav, bar];
  const h = hookHarness(
    "../app/live/focus.ts",
    {},
    {
      innerHeight: 900,
      getComputedStyle: () => ({ display: "block", position: "fixed" }),
      requestAnimationFrame: (fn) => {
        frames.set(++sequence, fn);
        return sequence;
      },
      cancelAnimationFrame: (id) => frames.delete(id),
      ResizeObserver: class {
        constructor(fn) {
          resized = fn;
        }
        observe() {}
        unobserve() {}
        disconnect() {}
      },
      MutationObserver: class {
        constructor(fn) {
          mutated = fn;
        }
        observe() {}
        disconnect() {}
      },
    },
  );
  const flush = () => {
    for (const [id, fn] of [...frames]) {
      frames.delete(id);
      fn();
    }
  };
  Object.assign(h.document, {
    head: {},
    body: {},
    documentElement: { style: { setProperty() {}, removeProperty() {} } },
    querySelector: (selector) =>
      selector === ".phone-live-nav" ? nav : selector.startsWith(".add-savebar") ? bar : null,
    querySelectorAll: () => bars,
    activeElement: null,
  });
  h.events.scrollBy = (value) => scrolls.push(value);
  try {
    h.render((m) => m.useLiveFocus("add"));
    flush();
    h.document.activeElement = {
      closest: (selector) => (selector === ".live-page" ? {} : null),
      getBoundingClientRect: () => ({ top: -53, bottom: 47 }),
    };
    bars = [nav, bar, notice];
    mutated([{ target: h.document.body }]);
    resized();
    flush();
    assert.equal(
      scrolls.length,
      0,
      "A background publication must not reveal the old caret while the person is pointing elsewhere",
    );
    h.document.dispatchEvent(new Event("focusin"));
    assert.equal(scrolls.length, 0);
    flush();
    assert.equal(scrolls.length, 1);
    assert.equal(scrolls[0].top, -65);
    h.events.dispatchEvent(new Event("resize"));
    assert.equal(scrolls.length, 1);
    flush();
    assert.equal(scrolls.length, 2);
  } finally {
    h.close();
  }
});

test("Phone Add restores Retry scroll space when the full-page capture stylesheet is removed", () => {
  const head = {},
    body = {},
    properties = new Map(),
    mutationTargets = new Map();
  let captured = false,
    mutated,
    resized;
  const nav = { getBoundingClientRect: () => ({ height: 64, top: 851 }) };
  const bar = { getBoundingClientRect: () => ({ height: 192, top: 659 }) };
  const h = hookHarness(
    "../app/live/focus.ts",
    {},
    {
      innerHeight: 915,
      cancelAnimationFrame() {},
      getComputedStyle: () => ({ display: "block", position: captured ? "absolute" : "fixed" }),
      ResizeObserver: class {
        constructor(fn) {
          resized = fn;
        }
        observe() {}
        unobserve() {}
        disconnect() {}
      },
      MutationObserver: class {
        constructor(fn) {
          mutated = fn;
        }
        observe(target, options) {
          mutationTargets.set(target, options);
        }
        disconnect() {
          mutationTargets.clear();
        }
      },
    },
  );
  const style = {
    setProperty: (name, value) => properties.set(name, value),
    removeProperty: (name) => properties.delete(name),
  };
  Object.assign(h.document, {
    head,
    body,
    documentElement: { style },
    querySelector: (selector) =>
      selector === ".phone-live-nav" ? nav : selector.startsWith(".add-savebar") ? bar : null,
    querySelectorAll: () => [nav, bar],
  });
  const captureStyle = (enabled) => {
    captured = enabled;
    if (mutationTargets.get(head)?.childList) mutated([{ type: "childList", target: head }]);
  };
  try {
    h.render((m) => m.useLiveFocus("add"));
    assert.equal(properties.get("--live-bottom-space"), "280px");
    captureStyle(true);
    resized();
    assert.equal(
      properties.get("--live-bottom-space"),
      "88px",
      "The temporarily absolute save bar is excluded from the fixed space",
    );
    // Returning to fixed can keep the same observed dimensions and bar nodes.
    captureStyle(false);
    assert.equal(
      properties.get("--live-bottom-space"),
      "280px",
      "Retry must have room to scroll above the fixed save bar immediately",
    );
  } finally {
    h.close();
  }
});

test("A late first-run account creation keeps newer name and kind; an unchanged creation closes its form", async () => {
  for (const newer of [false, true]) {
    const held = deferred(),
      sent = [];
    let revision = 0;
    const element = (type, props) => ({ type, props }),
      nodes = (node) =>
        !node || typeof node !== "object"
          ? []
          : Array.isArray(node)
            ? node.flatMap(nodes)
            : [node, ...nodes(node.props?.children)];
    const h = hookHarness("../app/first-run.tsx", {
      "./styles/first-run.css": {},
      "./data": {
        dashboard: { meta: { ledger: { id: "fictional", defaultCurrency: "USD" }, accounts: {} } },
      },
      "./ui": { Icon: "icon", dayLabel: (x) => x, money: () => "", useAppearance: () => ({}) },
      "./settings-dialog": { CurrencyOptions: "currencies" },
      "./live/api": {},
      "./live/statements-api": {},
      "./live/use-drafts": { statementNeedsAttention: () => false },
      "./live/ledger-check": {},
      "./date-time": {},
      "./formatting": {},
      "./live/interaction": {
        useInteractionSnapshot: (value) => [value, {}, () => {}],
        useActionGuard: () => ({
          touch: () => revision++,
          begin: () => revision,
          unchanged: (ticket) => ticket === revision,
          interaction: {},
        }),
      },
      "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
    });
    const row = {
      key: "file",
      id: "a".repeat(32),
      name: "Fictional.csv",
      session: { state: "account_needed", file_currency: "USD" },
    };
    const render = () =>
      h.render((m) =>
        m.FileItem({
          row,
          finishing: false,
          onChoose() {},
          onCreate: (spec) => {
            sent.push(spec);
            return held.promise;
          },
          onRemove() {},
          onUnlock() {},
        }),
      );
    const find = (predicate) => nodes(h.current).find(predicate);
    try {
      render();
      find(
        (n) => n.type === "button" && String(n.props.children).startsWith("Add an account"),
      ).props.onClick();
      render();
      find((n) => n.type === "input" && n.props.maxLength === 100).props.onChange({
        target: { value: "Willow original account" },
      });
      render();
      find((n) => n.type === "button" && n.props.className === "button primary").props.onClick();
      await h.settle();
      if (newer) {
        find((n) => n.type === "input" && n.props.maxLength === 100).props.onChange({
          target: { value: "Willow next account" },
        });
        render();
        find((n) => n.type === "select" && n.props.value === "bank").props.onChange({
          target: { value: "card" },
        });
        render();
        row.session.state = "reading";
        render();
        assert.ok(
          find((n) => n.props?.["aria-label"] === "New account"),
          "Reading the assigned file must not remount its open account fields",
        );
        row.session.state = "found";
        render();
      }
      held.resolve();
      await h.settle();
      assert.equal(sent[0].label, "Willow original account");
      assert.equal(sent[0].kind, "bank");
      if (newer) {
        assert.ok(
          find((n) => n.props?.["aria-label"] === "New account"),
          "Newer account fields must remain open after the old save",
        );
        assert.equal(
          find((n) => n.type === "input" && n.props.maxLength === 100).props.value,
          "Willow next account",
        );
        assert.equal(
          find((n) => n.type === "select" && n.props.value === "card").props.value,
          "card",
        );
      } else
        assert.equal(
          find((n) => n.props?.["aria-label"] === "New account"),
          undefined,
        );
    } finally {
      held.resolve();
      h.close();
    }
  }
});

test("An unmounted first-run account creator cannot overwrite a newer recovered form", async () => {
  const held = deferred();
  let local,
    saved,
    writes = 0;
  const element = (type, props) => ({ type, props }),
    nodes = (node) =>
      !node || typeof node !== "object"
        ? []
        : Array.isArray(node)
          ? node.flatMap(nodes)
          : [node, ...nodes(node.props?.children)];
  const h = hookHarness("../app/first-run.tsx", {
    "./styles/first-run.css": {},
    "./data": {
      dashboard: { meta: { ledger: { id: "fictional", defaultCurrency: "USD" }, accounts: {} } },
    },
    "./ui": { Icon: "icon", dayLabel: (x) => x, money: () => "", useAppearance: () => ({}) },
    "./settings-dialog": { CurrencyOptions: "currencies" },
    "./live/api": {},
    "./live/statements-api": {},
    "./live/use-drafts": { statementNeedsAttention: () => false },
    "./live/ledger-check": {},
    "./date-time": {},
    "./formatting": {},
    "./live/interaction": {
      useInteractionSnapshot: (value) => [value, {}, () => {}],
      useActionGuard: () => ({
        touch() {},
        begin: () => 0,
        unchanged: () => true,
        interaction: {},
      }),
    },
    "./live/retained-state": {
      useRetainedState: (_key, initial) => {
        local ??= typeof initial === "function" ? initial() : initial;
        saved ??= local;
        return [
          local,
          (next) => {
            local = typeof next === "function" ? next(local) : next;
            saved = local;
            writes++;
          },
          (next) => {
            local = typeof next === "function" ? next(local) : next;
          },
        ];
      },
    },
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
  });
  const render = () =>
    h.render((m) =>
      m.FileItem({
        row: {
          key: "file",
          id: "a".repeat(32),
          name: "Fictional.csv",
          session: { state: "account_needed", file_currency: "USD" },
        },
        finishing: false,
        onChoose() {},
        onCreate: () => held.promise,
        onRemove() {},
        onUnlock() {},
      }),
    );
  const find = (predicate) => nodes(h.current).find(predicate);
  try {
    render();
    find(
      (n) => n.type === "button" && String(n.props.children).startsWith("Add an account"),
    ).props.onClick();
    render();
    find((n) => n.type === "input" && n.props.maxLength === 100).props.onChange({
      target: { value: "Willow original" },
    });
    render();
    find((n) => n.type === "button" && n.props.className === "button primary").props.onClick();
    await h.settle();
    h.close();
    saved = { ...saved, label: "Willow recovered next" };
    const before = writes;
    held.resolve();
    await h.settle();
    assert.equal(saved.label, "Willow recovered next");
    assert.equal(writes, before, "No late setter may replace the next mounted form’s recovery");
  } finally {
    held.resolve();
    h.close();
  }
});

test("A late first-run account declaration assigns only an unchanged file in the mounted import", async () => {
  const outcomes = [];
  for (const mode of ["unchanged", "new-choice", "unmounted"]) {
    const held = deferred(),
      assignments = [],
      events = new EventTarget();
    events.location = { search: "?setup=import" };
    const element = (type, props) => ({ type, props }),
      nodes = (node) =>
        !node || typeof node !== "object"
          ? []
          : Array.isArray(node)
            ? node.flatMap(nodes)
            : [node, ...nodes(node.props?.children)];
    const id = "a".repeat(32),
      session = {
        id,
        original_name: "Fictional.csv",
        created_at: "2026-11-01",
        state: "account_needed",
        file_currency: "USD",
      };
    const h = hookHarness(
      "../app/first-run.tsx",
      {
        "./styles/first-run.css": {},
        "./data": {
          dashboard: {
            meta: { ledger: { id: "fictional", defaultCurrency: "USD" }, accounts: {} },
          },
          dataVersion: () => 0,
          subscribeData: () => () => {},
          reloadData: async () => {},
        },
        "./ui": {
          Icon: "icon",
          dayLabel: (x) => x,
          money: () => "",
          useAppearance: () => ["light", () => {}],
        },
        "./settings-dialog": { CurrencyOptions: "currencies" },
        "./live/api": {
          request: async (path, options) => {
            if (path === "setup/accounts") return held.promise;
            assignments.push(JSON.parse(options.body).account);
            return { ...session, assigned_account: JSON.parse(options.body).account };
          },
        },
        "./live/statements-api": { statementsApi: { list: async () => ({ sessions: [session] }) } },
        "./live/use-drafts": { statementNeedsAttention: () => false },
        "./live/ledger-check": {
          useLedgerCheckStatus: () => [null, () => {}],
          ledgerCheckBlock: () => null,
        },
        "./date-time": {},
        "./formatting": {},
        "./live/interaction": {
          useInteractionSnapshot: (value) => [value, {}, () => {}],
          useActionGuard: () => ({
            touch() {},
            begin: () => 0,
            unchanged: () => true,
            interaction: {},
          }),
        },
        "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
      },
      { window: events, URLSearchParams },
    );
    const render = () =>
      h.render((m) => {
        const root = m.default({ onDone() {} }),
          child = nodes(root).find((n) => n.type?.name === "Import");
        assert.ok(child);
        return child.type(child.props);
      });
    const item = () => nodes(h.current).find((n) => n.type?.name === "FileItem");
    try {
      render();
      await h.settle();
      const creating = item().props.onCreate({
        kind: "bank",
        label: "Willow original",
        currency: "USD",
      });
      await h.settle();
      if (mode === "new-choice") {
        item().props.onChoose("Assets:Bank:Cedar choice");
        await h.settle();
      }
      if (mode === "unmounted") h.close();
      held.resolve({ account: "Assets:Bank:Willow original" });
      await creating;
      await h.settle();
      outcomes.push({ mode, assignments });
    } finally {
      held.resolve({ account: "Assets:Bank:Willow original" });
      h.close();
    }
  }
  assert.deepEqual(outcomes, [
    { mode: "unchanged", assignments: ["Assets:Bank:Willow original"] },
    { mode: "new-choice", assignments: ["Assets:Bank:Cedar choice"] },
    { mode: "unmounted", assignments: [] },
  ]);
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

test("Newer edits after an uncertain correction get plain recovery words and no impossible Retry", async () => {
  const g = handHarness(undefined, true);
  try {
    g.holds.claim[0].resolve({ claim_token: "token", form: g.form });
    await g.h.settle();
    g.api.correct = async () => {
      throw Error("Reply lost");
    };
    g.submit();
    await g.h.settle();
    g.holds.form[0].resolve({ ok: true, checks: [], new_accounts: [], proposal_hash: "checked" });
    await g.h.settle();
    const description = g
      .nodes()
      .find((n) => n.type === "input" && n.props.value === "Fictional lunch");
    description.props.onChange({ target: { value: "Newer description" } });
    g.h.render();
    assert.ok(JSON.stringify(g.h.current).includes("earlier correction may already be saved"));
    assert.equal(g.button("Save").props.disabled, true);
    g.submit();
    await g.h.settle();
    assert.equal(g.holds.form.length, 1);
  } finally {
    g.holds.form?.forEach((hold) => hold.resolve({}));
    g.h.close();
  }
});

test("A committed statement discard replay clears its old refusal and shows its Trash destination", async () => {
  const g = statementHarness();
  try {
    g.lists[0].resolve(g.list(g.session("saved", "2026-11-05T10:00:01.000000+00:00")));
    await g.h.settle();
    g.button("Discard").props.onClick();
    await g.h.settle();
    assert.ok(
      g.nodes().some((node) => node.props?.role === "alert"),
      "The original refusal is visible",
    );
    g.h.events.dispatchEvent(
      new CustomEvent("direct-write-saved", {
        detail: { path: "statements/" + "s".repeat(32), body: "", result: undefined },
      }),
    );
    await g.h.settle();
    assert.equal(
      g.nodes().some((node) => node.props?.role === "alert"),
      false,
      "An exact-job Retry must clear the old refusal",
    );
    assert.ok(
      g.nodes().some((node) => node.props?.id === "statement-discarded"),
      "The committed discard has its own visible Trash destination",
    );
    assert.equal(g.button("Discard"), undefined);
    assert.ok(g.reloads.events);
  } finally {
    g.h.close();
  }
});

test("Statement discard completion keeps focus on a connected outside control", async () => {
  const g = statementHarness();
  try {
    const chosen = { isConnected: true },
      notice = {
        focus() {
          g.document.activeElement = notice;
        },
        scrollIntoView() {},
      };
    g.document.body = {};
    g.document.querySelector = (selector) => (selector === "#statement-discarded" ? notice : null);
    g.lists[0].resolve(g.list(g.session("saved", "2026-11-05T10:00:01.000000+00:00")));
    await g.h.settle();
    while (g.frames.length) g.frames.shift()();
    g.document.activeElement = chosen;
    g.h.events.dispatchEvent(
      new CustomEvent("direct-write-saved", {
        detail: { path: "statements/" + "s".repeat(32), body: "", result: undefined },
      }),
    );
    await g.h.settle();
    while (g.frames.length) g.frames.shift()();
    assert.equal(
      g.document.activeElement,
      chosen,
      "A connected control chosen during the save keeps focus",
    );
  } finally {
    g.h.close();
  }
});

test("An obsolete first claim cannot release or clear a reopened editor ownership generation", async () => {
  const stored = new Map(),
    old = handHarness(undefined, true, { stored });
  old.h.close();
  const current = handHarness(undefined, true, { stored });
  try {
    const token = current.calls[0][2];
    current.holds.claim[0].resolve({
      claim_token: token,
      form: current.form,
      original_form: current.form,
    });
    await current.h.settle();
    current
      .nodes()
      .find((n) => n.type === "input" && n.props.value === "Fictional lunch")
      .props.onChange({ target: { value: "New owner words" } });
    await current.h.settle();
    old.holds.claim[0].resolve({ claim_token: old.calls[0][2], form: old.form });
    await old.h.settle();
    assert.equal(
      old.calls.filter((c) => c[0] === "release").length,
      1,
      "An obsolete successful claim is relinquished",
    );
    assert.equal(
      old.calls.find((c) => c[0] === "release")[3],
      undefined,
      "Release never carries the old opening form",
    );
    assert.equal(
      stored.get("hand-claim-fixture-" + "d".repeat(32)),
      token,
      "The newer token survives",
    );
    assert.notEqual(old.calls[0][2], token, "Every mounted editor has a new ownership generation");
  } finally {
    old.h.close();
    current.h.close();
  }
});

test("Cancel stays disabled after a Save reply is lost and explains the unknown outcome", async () => {
  const g = handHarness(undefined, true);
  try {
    g.holds.claim[0].resolve({ claim_token: g.calls[0][2], form: g.form, original_form: g.form });
    await g.h.settle();
    g.api.correct = async () => {
      throw Error("Reply lost");
    };
    g.submit();
    await g.h.settle();
    g.holds.form[0].resolve({ ok: true, checks: [], new_accounts: [], proposal_hash: "checked" });
    await g.h.settle();
    assert.equal(g.button("Cancel").props.disabled, true);
    assert.match(JSON.stringify(g.h.current), /result is unknown/);
  } finally {
    g.h.close();
  }
});

test("Confirmed Cancel clears all four actual recovery keys and removes the draft retry shelf entry", async () => {
  let items = [
    {
      id: "failed",
      path: "entries/entry/corrections/" + "d".repeat(32),
      state: "failed",
      outcomeUnknown: false,
    },
  ];
  const removed = [];
  const g = handHarness(
    {
      subscribeWrites: () => () => {},
      writeSnapshot: () => items,
      dismissWrite: (id) => {
        removed.push(id);
        items = [];
      },
    },
    true,
  );
  try {
    g.holds.claim[0].resolve({ claim_token: g.calls[0][2], form: g.form, original_form: g.form });
    await g.h.settle();
    for (const [field, value] of Object.entries({
      form: g.form,
      sources: [],
      reason: "",
      version: "original",
    }))
      g.stored.set("ledger-form-fixture-hand-" + g.draft.id + "-" + field, JSON.stringify(value));
    assert.equal([...g.stored.keys()].filter((k) => k.startsWith("ledger-form")).length, 4);
    g.button("Cancel").props.onClick();
    await g.h.settle();
    assert.deepEqual(removed, ["failed"], "Retry disappears before the Cancel reply can be held");
    g.holds.cancel[0].resolve({ cancelled: true });
    await g.h.settle();
    assert.equal([...g.stored.keys()].filter((k) => k.startsWith("ledger-form")).length, 0);
    assert.deepEqual(removed, ["failed"]);
  } finally {
    g.h.close();
  }
});

test("Cancel asks about kept source-only, attachment-only and fix edits from an earlier visit", async () => {
  for (const kind of ["sources", "files", "fix"]) {
    const correction = {
      entry_id: "entry",
      version: "original",
      sources: [],
      before: {
        description: "Saved entry",
        postings: [],
        evidence: kind === "sources" ? ["Bills/saved.png"] : [],
      },
    };
    const g = handHarness(undefined, true, {
      draft: {
        correction,
        files:
          kind === "files" ? [{ id: "file", original_name: "Kept.png", name: "kept.png" }] : [],
        ...(kind === "fix" ? { ledger_fix: { state: "ready", title: "Fictional fix" } } : {}),
      },
    });
    try {
      const baseline = structuredClone(g.form);
      if (kind === "fix") baseline.entry.description = "Agent proposal";
      g.holds.claim[0].resolve({
        claim_token: g.calls[0][2],
        form: g.form,
        original_form: baseline,
        baseline: { form: baseline, sources: correction.before.evidence, reason: "", files: [] },
      });
      await g.h.settle();
      g.button("Cancel").props.onClick();
      await g.h.settle();
      assert.ok(
        g.nodes().some((n) => n.type === "dialog"),
        kind + " cannot disappear without asking",
      );
    } finally {
      g.h.close();
    }
  }
});

test("A lost Cancel reply is confirmed by replay before clearing this draft recovery", async () => {
  const g = handHarness(undefined, true);
  let attempts = 0;
  try {
    g.holds.claim[0].resolve({ claim_token: g.calls[0][2], form: g.form, original_form: g.form });
    await g.h.settle();
    for (const [field, value] of Object.entries({
      form: g.form,
      sources: [],
      reason: "",
      version: "original",
    }))
      g.stored.set("ledger-form-fixture-hand-" + g.draft.id + "-" + field, JSON.stringify(value));
    g.api.cancelEdit = async () => {
      if (++attempts === 1) throw Error("Lost acknowledgement");
      return { cancelled: true };
    };
    g.button("Cancel").props.onClick();
    await g.h.settle();
    assert.equal(attempts, 2);
    assert.equal(g.done, 1);
    assert.equal(g.stored.size, 0);
  } finally {
    g.h.close();
  }
});

test("Discard proposal flushes immediate reason and source edits and holds its claim until Trash", async () => {
  const g = handHarness(undefined, true, {
    draft: {
      ledger_fix: { state: "ready", title: "Fictional check" },
      correction: {
        entry_id: "entry",
        version: "original",
        sources: ["Bills/saved.png"],
        before: { description: "Saved entry", postings: [], evidence: ["Bills/saved.png"] },
      },
    },
  });
  try {
    g.holds.claim[0].resolve({ claim_token: g.calls[0][2], form: g.form, original_form: g.form });
    await g.h.settle();
    g.nodes()
      .find(
        (n) =>
          n.type === "label" &&
          Array.isArray(n.props.children) &&
          n.props.children[0] === "Reason (optional)",
      )
      .props.children[1].props.onChange({ target: { value: "Immediate reason" } });
    await g.h.settle();
    g.nodes()
      .find((n) => n.type === "input" && n.props.type === "checkbox" && n.props.checked === true)
      .props.onChange({ target: { checked: false } });
    await g.h.settle();
    g.nodes()
      .find((n) => n.type?.name === "LedgerFixNotice")
      .props.onDiscard();
    await g.h.settle();
    g.holds.claim[1].resolve({ claim_token: g.calls[0][2], form: g.form });
    await g.h.settle();
    assert.equal(
      g.calls.at(-1)[0],
      "form",
      "The complete current form is written before atomic Discard",
    );
    assert.deepEqual(JSON.parse(JSON.stringify(g.calls.at(-1).slice(4))), [[], "Immediate reason"]);
    g.holds.form.at(-1).resolve({});
    await g.h.settle();
    assert.equal(g.calls.at(-1)[0], "discard");
    assert.equal(g.calls.at(-1)[2], g.calls[0][2]);
    assert.equal(g.calls.filter((c) => c[0] === "release").length, 0);
    g.holds.discard.at(-1).resolve({});
    await g.h.settle();
    assert.equal(g.done, 1);
  } finally {
    g.h.close();
  }
});

test("A late Cancel confirmation cannot clear a newer owner with identical recovery bytes", async () => {
  const g = handHarness(undefined, true);
  try {
    g.holds.claim[0].resolve({ claim_token: g.calls[0][2], form: g.form, original_form: g.form });
    await g.h.settle();
    for (const [field, value] of Object.entries({
      form: g.form,
      sources: [],
      reason: "",
      version: "original",
    }))
      g.stored.set("ledger-form-fixture-hand-" + g.draft.id + "-" + field, JSON.stringify(value));
    g.button("Cancel").props.onClick();
    await g.h.settle();
    g.h.close();
    g.stored.set("hand-claim-fixture-" + g.draft.id, "new-owner-token");
    g.holds.cancel[0].resolve({ cancelled: true });
    await g.h.settle();
    assert.equal([...g.stored.keys()].filter((k) => k.startsWith("ledger-form")).length, 4);
    assert.equal(g.stored.get("hand-claim-fixture-" + g.draft.id), "new-owner-token");
  } finally {
    g.h.close();
  }
});

test("A gateway timeout after Cancel is replayed to confirm the discarded recovery", async () => {
  const g = handHarness(undefined, true);
  let attempts = 0;
  try {
    g.holds.claim[0].resolve({ claim_token: g.calls[0][2], form: g.form, original_form: g.form });
    await g.h.settle();
    for (const [field, value] of Object.entries({
      form: g.form,
      sources: [],
      reason: "",
      version: "original",
    }))
      g.stored.set("ledger-form-fixture-hand-" + g.draft.id + "-" + field, JSON.stringify(value));
    g.api.cancelEdit = async () => {
      if (++attempts === 1) throw new g.ApiError(504, "Gateway reply lost");
      return { cancelled: true };
    };
    g.button("Cancel").props.onClick();
    await g.h.settle();
    assert.equal(attempts, 2);
    assert.equal(g.done, 1);
    assert.equal(g.stored.size, 0);
  } finally {
    g.h.close();
  }
});

test("A reordered obsolete claim is released without deleting the refused successor recovery token", async () => {
  const stored = new Map([["hand-claim-fixture-" + "d".repeat(32), "a".repeat(64)]]);
  const old = handHarness(undefined, true, { stored });
  old.h.close();
  const next = handHarness(undefined, true, { stored });
  try {
    const refused = next.calls[0][2];
    next.holds.claim[0].reject(Error("Another page is finishing this item"));
    await next.h.settle();
    old.holds.claim[0].resolve({ claim_token: old.calls[0][2], form: old.form });
    await old.h.settle();
    const release = old.calls.find((c) => c[0] === "release");
    assert.ok(release, "The reordered successful owner cannot strand the claim");
    assert.equal(release[3], undefined);
    assert.equal(stored.get("hand-claim-fixture-" + "d".repeat(32)), refused);
    old.holds.release[0].resolve({});
    await old.h.settle();
  } finally {
    old.h.close();
    next.h.close();
  }
});

test("An unmounted successful claim keeps its recovery token until release is acknowledged", async () => {
  const g = handHarness(undefined, true);
  g.h.close();
  try {
    const token = g.calls[0][2];
    g.holds.claim[0].resolve({ claim_token: token, form: g.form });
    await g.h.settle();
    assert.equal(g.stored.get("hand-claim-fixture-" + "d".repeat(32)), token);
    g.holds.release[0].reject(Error("Release reply lost"));
    await g.h.settle();
    assert.equal(g.stored.get("hand-claim-fixture-" + "d".repeat(32)), token);
  } finally {
    g.h.close();
  }
});

test("A stale saved rule shows the receipt due date and Keep paused sends the visible proposal", async () => {
  const writes = [],
    proposal = "c".repeat(32),
    rule = {
      id: "b".repeat(16),
      description: "Willow Studio",
      version: "d".repeat(64),
      lifecycle: "paused",
      date: "2026-11-15",
      review: { id: proposal, rule_verdict: "propose-removal" },
    };
  const element = (type, props) => ({ type, props });
  const nodes = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(nodes)
        : [node, ...nodes(node.props?.children)];
  const h = hookHarness("../app/live/rule-saved.tsx", {
    "./pending-actions": { ActionFeedback: "feedback" },
    "../../scripts/recurring-ui.mjs": { cadenceLabel: () => "" },
    "../ui": { dayLabel: (x) => x },
    "../rule-editor": { RuleEditor: "editor" },
    "./rules-api": {
      useRules: () => ({ data: { rules: [rule], fresh: false }, ready: true }),
      useRuleOperation: () => ({
        operate: async (body) => {
          writes.push(body);
          return true;
        },
      }),
    },
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
  });
  try {
    const tree = h.render((m) =>
      m.RuleSaved({
        draft: {
          result: {
            audit_id: "receipt",
            outcome: "added",
            resume_rules: [rule],
            next_due: "2026-12-15",
            rule: { id: rule.id },
          },
        },
        online: true,
      }),
    );
    assert.ok(
      nodes(tree).some(
        (node) =>
          node.type === "p" &&
          Array.isArray(node.props.children) &&
          node.props.children.at(-1) === "2026-12-15",
      ),
    );
    nodes(tree)
      .find((node) => node.type === "button" && node.props.children === "Keep paused")
      .props.onClick();
    await h.settle();
    assert.deepEqual(JSON.parse(JSON.stringify(writes)), [
      { action: "kept", rule_id: rule.id, version: rule.version, review_proposal_id: proposal },
    ]);
  } finally {
    h.close();
  }
});

test("The receipt rule card sends each rule's version, waits for unversioned rules and reloads after a refusal", async () => {
  const writes = [],
    reloads = [],
    answers = [true, true, false],
    made = { id: "a".repeat(16), description: "Reed Hall", version: "1".repeat(64) },
    paused = { id: "b".repeat(16), description: "Willow Studio", version: "2".repeat(64) },
    built = { id: "c".repeat(16), description: "Fern Rooms" };
  const element = (type, props) => ({ type, props });
  const nodes = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(nodes)
        : [node, ...nodes(node.props?.children)];
  const h = hookHarness("../app/live/rule-saved.tsx", {
    "./pending-actions": { ActionFeedback: "feedback" },
    "../../scripts/recurring-ui.mjs": { cadenceLabel: () => "" },
    "../ui": { dayLabel: (x) => x },
    "../rule-editor": { RuleEditor: "editor" },
    "./rules-api": {
      useRules: () => ({
        data: {
          rules: [
            { ...made, lifecycle: "active" },
            { ...paused, lifecycle: "paused" },
            { ...built, lifecycle: "paused" },
          ],
        },
        ready: true,
        refresh: () => reloads.push("rules"),
      }),
      useRuleOperation: () => ({
        operate: async (body) => {
          writes.push(body);
          return answers.shift();
        },
      }),
    },
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
  });
  const show = () =>
    h.render((m) =>
      m.RuleSaved({
        draft: {
          result: {
            audit_id: "receipt",
            outcome: "added",
            made_rules: [made.id],
            resume_rules: [{ id: paused.id }, { id: built.id }],
          },
        },
        online: true,
      }),
    );
  const buttons = (label) =>
    nodes(show()).filter((node) => node.type === "button" && node.props.children === label);
  try {
    // A rule read from the built snapshot has no version: its controls wait with a reason.
    assert.deepEqual(
      buttons("Resume").map((button) => button.props.disabled),
      [false, true],
    );
    assert.equal(buttons("Keep paused")[1].props.disabled, true);
    assert.ok(
      nodes(show()).some(
        (node) => node.type === "p" && node.props.children === "Waiting for the current rule.",
      ),
    );
    buttons("Resume")[0].props.onClick();
    await h.settle();
    buttons("Don’t make a rule")[0].props.onClick();
    await h.settle();
    assert.deepEqual(reloads, []);
    buttons("Keep paused")[0].props.onClick();
    await h.settle();
    assert.deepEqual(JSON.parse(JSON.stringify(writes)), [
      { action: "resumed", rule_id: paused.id, version: paused.version },
      { action: "removed", rule_id: made.id, version: made.version },
      { action: "kept", rule_id: paused.id, version: paused.version },
    ]);
    // The refused Keep paused reloads the rules; the server's message stays on the card.
    assert.deepEqual(reloads, ["rules"]);
    buttons("Edit rule")[0].props.onClick();
    await h.settle();
    assert.equal(
      nodes(show()).find((node) => node.type === "editor").props.rule.version,
      made.version,
    );
  } finally {
    h.close();
  }
});

test("Working to Added shows the receipt date until the post-commit Rules list arrives", async () => {
  const element = (type, props) => ({ type, props });
  const requests = [],
    feed = hookHarness("../app/live/rules-api.ts", {
      "../data": {},
      "./add-patterns": { fetchAddPatterns: async () => ({ rules: [] }) },
      "../date-time": {},
      "./use-drafts": {},
      "./api": {
        readSnapshot: (path) => {
          assert.equal(path, "rules?compact=1");
          const reply = deferred();
          requests.push({
            resolve: (value) =>
              reply.resolve({
                etag: value.fresh === false ? null : `W/"p${value.projection ?? 0}"`,
                value,
                ...(value.fresh === false ? { fresh: false } : {}),
              }),
            reject: reply.reject,
          });
          return reply.promise;
        },
      },
    }),
    h = hookHarness("../app/live/rule-saved.tsx", {
      "./pending-actions": { ActionFeedback: "feedback" },
      "../../scripts/recurring-ui.mjs": {},
      "../ui": { dayLabel: (x) => x },
      "../rule-editor": {},
      "./rules-api": {
        useRules: (online) => feed.render((m) => m.useRules(online)),
        useRuleOperation: () => ({}),
      },
      "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
    });
  const rule = { id: "dues", description: "Studio", date: "2026-11-15" },
    show = (draft) => h.render((m) => m.RuleSaved({ draft, online: true })),
    working = { id: "payment", state: "running", result: null },
    added = {
      ...working,
      state: "completed",
      result: {
        audit_id: "receipt",
        next_due: "2026-12-15",
        rule: { id: rule.id },
        outcome: "added",
      },
    };
  const due = (tree) =>
    tree.props.children.find((node) => node?.type === "p").props.children.at(-1);
  try {
    assert.equal(show(working), null);
    // A read started while Working would have returned the pre-payment date.
    requests[0]?.resolve({ rules: [rule], suggestions: [], projection: 1 });
    await feed.settle();
    assert.equal(due(show(added)), "2026-12-15");
    assert.equal(requests.length, 1);
    requests[0].resolve({ rules: [rule], suggestions: [], projection: 1, fresh: false });
    await feed.settle();
    assert.equal(due(show(added)), "2026-12-15");
    await feed.advance(400);
    requests[1].resolve({
      rules: [{ ...rule, date: "2026-12-20" }],
      suggestions: [],
      projection: 2,
    });
    await feed.settle();
    assert.equal(due(show(added)), "2026-12-20");
  } finally {
    h.close();
    feed.close();
  }
});
