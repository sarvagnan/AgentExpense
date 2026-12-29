import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { deferred, hookHarness, stubImports } from "./hook-harness.mjs";
import {
  LABELS,
  SOURCES,
  buildDraftPieces,
  buildSentence,
  draftPieces,
} from "../app/live/builder.ts";
import { commodityAmount } from "../scripts/formatting.mjs";

function savedDraftHarness(api, onAction = async () => {}) {
  const file = "../app/live/drafts.tsx";
  const deps = stubImports(file);
  const nodes = (n) =>
    !n || typeof n !== "object"
      ? []
      : Array.isArray(n)
        ? n.flatMap(nodes)
        : [n, ...nodes(n.props?.children)];
  const ErrorText = ({ children, ...props }) =>
    children ? { type: "p", props: { ...props, role: "alert", children } } : null;
  const element = (type, props) => (type === ErrorText ? ErrorText(props) : { type, props });
  const patterns = { patterns: {}, people: [], accounts: [] };
  const extensions = { fuel: {} };
  Object.assign(deps, {
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
    "../data": {
      dashboard: { meta: { ledger: { extensions, defaultCurrency: "INR" }, accounts: {} } },
    },
    "../ui": { ErrorText, money: (value) => String(value), plural: () => "", announce() {} },
    "../date-time": { formatTimestamp: () => "", formatCalendarDate: (value) => value },
    "./add-patterns": { fetchAddPatterns: async () => patterns },
    "./answers": { useAnswer: () => ({ flush: async () => {}, clear() {} }) },
    "./direct-writes": { subscribeWrites: () => () => {}, writeSnapshot: () => [] },
    "./edit-recovery": { editSaveReason: () => null },
    "./builder": { LABELS, SOURCES, buildDraftPieces },
    "../../scripts/formatting.mjs": { commodityAmount },
    "./api": { api },
  });
  delete deps["./write-completion"];
  const h = hookHarness(file, deps);
  const open = (id = "a".repeat(32), server = {}) => {
    h.close();
    h.render(({ DraftDetail }) =>
      DraftDetail({
        draft: { id, state: "editing", text: "petrol", files: [], questions: [], ...server },
        onAction,
      }),
    );
  };
  open();
  return { h, open, find: (predicate) => nodes(h.current).find(predicate), patterns, extensions };
}

test("Queue previews and sends the same fuel pieces as Add", async () => {
  let patched;
  const { h, find, patterns, extensions } = savedDraftHarness({
    edit: async (_id, _text, pieces) => (patched = pieces),
  });
  const words = "petrol 8.5l 875.25";
  const expected = draftPieces(buildSentence(words, { ...patterns, extensions }), {});
  try {
    await h.settle();
    find((node) => node.type === "textarea").props.onChange({ target: { value: words } });
    await h.settle();
    assert.deepEqual(patched, expected);
    assert.equal(patched.pattern, "fuel");
    assert.equal(patched.fields.amount.value, "875.25");
    assert.equal(patched.fields.litres.value, "8.5");
    const preview = find((node) => node.props?.className === "queue-pieces");
    assert.match(JSON.stringify(preview), /875\.25/);
    assert.match(JSON.stringify(preview), /Litres/);
  } finally {
    h.close();
  }
});

for (const [button, expected] of [
  ["Send to the agent", ["edit", "edit", "save"]],
  ["Discard", ["edit", "discard"]],
]) {
  test("A failed Queue autosave does not block " + button, async () => {
    const calls = [];
    let online = false;
    const words = "petrol 8.5l 875.25";
    const { h, open, find } = savedDraftHarness({
      edit: async (_id, value, pieces) => {
        calls.push("edit");
        assert.equal(value, words);
        assert.equal(pieces.fields.litres.value, "8.5");
        if (!online) throw Error("Offline");
      },
      save: async () => calls.push("save"),
      discard: async () => calls.push("discard"),
    });
    try {
      const textarea = find((node) => node.type === "textarea");
      textarea.props.onChange({ target: { value: words } });
      textarea.props.onBlur();
      await h.settle();
      assert.equal(
        find((node) => node.props?.className === "live-error")?.props.children,
        "Offline",
      );
      online = true;
      open();
      assert.equal(find((node) => node.type === "textarea").props.value, words);
      find((node) => node.type === "button" && node.props.children === button).props.onClick();
      await h.settle();
      assert.deepEqual(calls, expected);
      assert.equal(
        find((node) => node.props?.className === "live-error"),
        undefined,
      );
    } finally {
      h.close();
    }
  });
}

test("A reopened Queue item shows newer words from the server over its own saved ones", async () => {
  const { h, open, find } = savedDraftHarness({
    edit: async () => ({ updated_at: "2026-12-29T10:00:05" }),
  });
  const words = () => find((node) => node.type === "textarea").props;
  try {
    words().onChange({ target: { value: "petrol 25" } });
    await h.settle();
    open("a".repeat(32), { updated_at: "2026-12-29T10:00:00" });
    assert.equal(words().value, "petrol 25");
    open("a".repeat(32), { text: "petrol 30", updated_at: "2026-12-29T10:00:09" });
    assert.equal(words().value, "petrol 30");
  } finally {
    h.close();
  }
});

test("Reopened Queue items keep their latest words and separate autosave chains", async () => {
  const first = "a".repeat(32),
    second = "b".repeat(32);
  const held = deferred(),
    calls = [];
  const { h, open, find } = savedDraftHarness({
    edit: async (id, value) => {
      calls.push(["edit", id, value]);
      if (value === "petrol 25") await held.promise;
    },
    save: async (id) => calls.push(["save", id]),
    discard: async (id) => calls.push(["discard", id]),
  });
  const textarea = () => find((node) => node.type === "textarea").props;
  const click = (label) =>
    find((node) => node.type === "button" && node.props.children === label).props.onClick();
  try {
    textarea().onChange({ target: { value: "petrol 25" } });
    await h.settle();
    open(second);
    textarea().onChange({ target: { value: "second item 30" } });
    await h.settle();
    open(first);
    assert.equal(textarea().value, "petrol 25");
    textarea().onChange({ target: { value: "petrol 40" } });
    await h.settle();
    click("Send to the agent");
    await h.settle();
    assert.deepEqual(calls, [
      ["edit", first, "petrol 25"],
      ["edit", second, "second item 30"],
    ]);
    held.resolve();
    await h.settle();
    assert.deepEqual(calls.slice(2), [
      ["edit", first, "petrol 40"],
      ["save", first],
    ]);
    open(second);
    assert.equal(textarea().value, "second item 30");
    click("Discard");
    await h.settle();
    assert.deepEqual(calls.at(-1), ["discard", second]);
    open(second);
    assert.equal(textarea().value, "petrol");
  } finally {
    held.resolve();
    await h.settle();
    h.close();
  }
});

for (const action of ["Send to the agent", "Discard"]) {
  test("Reopened Queue " + action + " waits for an outstanding edit", async () => {
    const held = deferred(),
      calls = [];
    const { h, open, find } = savedDraftHarness({
      edit: async () => {
        calls.push("edit");
        await held.promise;
      },
      save: async () => calls.push("action"),
      discard: async () => calls.push("action"),
    });
    try {
      find((node) => node.type === "textarea").props.onChange({ target: { value: "latest" } });
      await h.settle();
      open();
      find((node) => node.type === "button" && node.props.children === action).props.onClick();
      await h.settle();
      assert.deepEqual(calls, ["edit"]);
      held.resolve();
      await h.settle();
      assert.deepEqual(calls, ["edit", "action"]);
    } finally {
      held.resolve();
      await h.settle();
      h.close();
    }
  });
}

test("A failed receipt reading returns its saved payment to Needs you without pretending the payment failed", () => {
  const dependencies = stubImports("../app/live/drafts.tsx");
  dependencies["react/jsx-runtime"] = { jsx: () => null, jsxs: () => null, Fragment: "fragment" };
  const h = hookHarness("../app/live/drafts.tsx", dependencies);
  const saved = {
    id: "a".repeat(32),
    state: "added",
    text: "Fictional saved payment",
    created_at: "2026-11-01",
    files: [],
    receipt_reading: { state: "failed", message: "No receipt details changed." },
  };
  try {
    let groups;
    h.render((module) => {
      groups = module.queueGroups([saved]);
      return null;
    });
    assert.deepEqual(
      JSON.parse(
        JSON.stringify(groups.map((group) => [group.name, group.items.map((item) => item.id)])),
      ),
      [
        ["Needs you", [saved.id]],
        ["In progress", []],
        ["Saved for later", []],
      ],
    );
    assert.equal(groups[0].items[0].state, "added");
    h.render((module) => {
      groups = module.queueGroups([{ ...saved, receipt_reading: { state: "question" } }]);
      return null;
    });
    assert.deepEqual(
      groups[0].items.map((item) => item.id),
      [saved.id],
      "A receipt that disagrees with its saved payment asks in Needs you",
    );
    h.render((module) => {
      groups = module.queueGroups([{ ...saved, receipt_reading: { state: "done" } }]);
      return null;
    });
    assert.equal(groups.flatMap((group) => group.items).length, 0);
  } finally {
    h.close();
  }
});

test("Queue excludes saved payments from its totals and shows live details while holding the list", () => {
  const element = (type, props) => ({ type, props }),
    nodes = (n) =>
      !n || typeof n !== "object"
        ? []
        : Array.isArray(n)
          ? n.flatMap(nodes)
          : [n, ...nodes(n.props?.children)];
  const dependencies = stubImports("../app/live/drafts.tsx");
  let opened = "",
    heldDrafts;
  Object.assign(dependencies, {
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
    "../ui": {
      useQueryState: (name, initial) => [name === "draft" ? opened : initial, () => {}],
      Icon: "icon",
      PageHeader: "header",
      plural: () => "",
      money: (v, c) => `${v} ${c}`,
    },
    "../data": { dashboard: { meta: { ledger: { defaultCurrency: "USD" }, accounts: {} } } },
    "./statements-api": { statementHref: (id) => "/expenses/queue/?session=" + id },
    "./api": { isRemoved: () => false },
    "./agent-status": { agentBlocked: () => false },
    "./interaction": {
      useInteractionSnapshot: (v) => [{ ...v, drafts: heldDrafts ?? v.drafts }, {}, () => {}],
    },
    "./ledger-check": { LedgerCheckDetail: "ledger-check-detail" },
    "./use-drafts": { isRunning: () => false },
    "../date-time": { formatTimestamp: (x) => x },
  });
  Object.assign(dependencies, {
    "./builder": { mentionsPoints: () => false },
    "../../scripts/account-metadata.mjs": {
      isPointsCurrency: () => false,
      paymentAccounts: () => ({}),
    },
    "../../scripts/formatting.mjs": {
      commodityAmount: (v, c) => `${v} ${c}`,
      isCurrency: () => true,
    },
  });
  const h = hookHarness("../app/live/drafts.tsx", dependencies),
    base = {
      created_at: "2026-11-01",
      files: [],
      questions: [],
      pieces: {
        fields: {
          amount: { source: "typed", value: "100" },
          currency: { source: "typed", value: "USD" },
        },
      },
    };
  const live = {
    drafts: [
      {
        ...base,
        id: "a".repeat(32),
        state: "added",
        text: "Saved payment",
        receipt_reading: { state: "failed" },
      },
      { ...base, id: "b".repeat(32), state: "failed", text: "Unfinished addition" },
    ],
    statements: [],
    ledgerCheck: null,
    online: true,
    agent: { state: "ready" },
    attention: 2,
    refresh: async () => {},
  };
  try {
    h.render((m) => m.default({ live }));
    const heading = nodes(h.current).find(
      (n) => n.type === "h2" && n.props.className === "queue-heading",
    );
    assert.match(JSON.stringify(heading), /100 USD/);
    assert.doesNotMatch(JSON.stringify(heading), /200 USD/);

    const failed = live.drafts[1];
    opened = failed.id;
    heldDrafts = [live.drafts[0], { ...failed, state: "working" }];
    h.render();
    const detail = nodes(h.current).find((n) => n.type === h.exports.DraftDetail);
    assert.equal(detail.props.draft.state, "failed");
    const inProgress = nodes(h.current).find(
      (n) => n.type === "section" && n.props["aria-label"] === "In progress",
    );
    assert.ok(nodes(inProgress).some((n) => n.type === "a" && n.props.href.endsWith(failed.id)));
  } finally {
    h.close();
  }
});

test("A resolved fix has a Resolved Queue label even in an older failed snapshot", () => {
  const dependencies = stubImports("../app/live/drafts.tsx");
  dependencies["react/jsx-runtime"] = { jsx: () => null, jsxs: () => null, Fragment: "fragment" };
  const h = hookHarness("../app/live/drafts.tsx", dependencies);
  try {
    for (const state of ["failed", "question", "working", "queued"])
      assert.equal(h.exports.draftStatus({ state, ledger_fix: { state: "resolved" } }), "Resolved");
  } finally {
    h.close();
  }
});
