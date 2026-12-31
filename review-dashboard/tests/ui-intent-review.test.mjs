import test from "node:test";
import assert from "node:assert/strict";
import { deferred, hookHarness, jsx, nodes, storageOf, stubImports } from "./hook-harness.mjs";
import * as navigation from "../scripts/edit-navigation.mjs";
import { accountFieldLabel } from "../app/account-labels.ts";
function editRecoveryHarness(api, stored) {
  return hookHarness(
    "../app/live/edit-recovery.ts",
    {
      "./api": { api },
      "../data": { dashboard: { meta: { ledger: { id: "fixture" } } } },
      "./retained-state": "actual",
    },
    { sessionStorage: storageOf(stored) },
  );
}

test("both words dialogs reopen after a native close during a send", async (t) => {
  const dialogProps = { records: ["fictional"], entries: ["fictional"], onSaved() {} };
  for (const [file, name] of [
    ["../app/fix-in-words.tsx", "FixInWordsButton"],
    ["../app/change-set.tsx", "ChangeDialog"],
  ]) {
    await t.test(name, () => {
      let opened = 0,
        closed = 0,
        busy = true;
      const dialog = {
        open: false,
        showModal() {
          opened++;
          this.open = true;
        },
        close() {},
        querySelector: () => null,
      };
      const nativeClose = () => {
        dialog.open = false;
        h.current.props.onClose();
      };
      const element = (type, props) => {
        if (type === "dialog") props.ref.current = dialog;
        return { type, props };
      };
      const h = hookHarness(file, {
        ...stubImports(file),
        "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
        "react-dom": { createPortal: (content) => content },
        "./data": { dashboard: { meta: { accounts: {} } } },
        "./ui": { plural: (n, word) => `${n} ${word}` },
        "./words-request": { useWordsRequest: () => ({ busy }) },
      });
      try {
        if (name === "FixInWordsButton") {
          const button = h.render((m) => m[name](dialogProps));
          nodes(button)
            .find((n) => n.type === "button")
            .props.onClick({
              currentTarget: { focus() {} },
            });
          const words = h.render().props.children[1].type;
          h.close();
          h.render(() => words({ ...dialogProps, close: () => closed++ }));
        } else h.render((m) => m[name]({ ...dialogProps, close: () => closed++ }));
        h.current.props.onCancel({ preventDefault() {} });
        assert.equal(closed, 0);
        nativeClose();
        assert.equal(opened, 2, "The native close reopens the mounted dialog during the send");
        busy = false;
        h.render().props.onCancel({ preventDefault() {} });
        assert.equal(closed, 1);
        nativeClose();
        assert.equal(closed, 2, "A native close after the reply leaves no hidden dialog behind");
        assert.equal(opened, 2);
      } finally {
        h.close();
      }
    });
  }
});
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

test("Rule version refusals are final while uncertain writes retry the exact request", async () => {
  for (const failure of [
    "The rule changed; reload it",
    "The rule version is missing; reload it",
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
    base = { entry: { description: "Draft A server words" } };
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
  const h = editRecoveryHarness(api, stored);
  await h.exports.discardEdit({
    id: "A",
    state: "question",
    correction: { entry_id: "entry", sources: ["Bills/a.png"], reason: "A reason" },
  });
  assert.equal(sent[0][2].entry.description, "Draft A server words");
  assert.deepEqual(sent[0].slice(3), [["Bills/a.png"], "A reason"]);
  assert.equal(stored.get("ledger-form-fixture-hand-B-reason"), JSON.stringify("B reason"));
});

test("Queue only offers a person payer already used by the entry", () => {
  const path = "../app/live/drafts.tsx";
  const person = "Liabilities:Payables:Rowan";
  const deps = stubImports(path);
  Object.assign(deps, {
    "react/jsx-runtime": {
      jsx,
      jsxs: jsx,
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
    "../account-labels": { accountFieldLabel },
    "../date-time": { formatTimestamp: (value) => value },
    "./answers": { useAnswer: () => ({ text: "" }) },
    "./write-completion": { useCommittedError: () => ["", () => {}] },
    "./direct-writes": { subscribeWrites: () => () => {} },
    "./edit-recovery": { editSaveReason: () => "" },
    "./api": { request: async () => ({ trash_days: 30 }) },
    "../review/effect-action": { EffectAction: "button" },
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

test("Queued fix Discard without recovery goes straight to the atomic discard endpoint", async () => {
  const calls = [],
    h = editRecoveryHarness({
      claim: async () => {
        throw Error("A queued discard must not claim then release");
      },
      discard: async (...args) => calls.push(args),
    });
  await h.exports.discardEdit({
    id: "queued",
    state: "queued",
    files: [],
    correction: { entry_id: "entry", sources: [] },
    ledger_fix: { state: "queued" },
  });
  assert.deepEqual(calls, [["queued", undefined]]);
});

test("Save-aware discard guard distinguishes this draft from other writes and known refusals", () => {
  const h = editRecoveryHarness({}),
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

test("Resolved notice Discard does not wait for an edit claim when there are no local edits", async () => {
  const calls = [];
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
  const h = editRecoveryHarness(api);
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
  const h = editRecoveryHarness(api, stored);
  try {
    await h.exports.discardEdit(draft);
    assert.equal([...stored.keys()].filter((k) => k.startsWith("ledger-form")).length, 0);
  } finally {
    h.close();
  }
});

function reviewCardHarness({ status = "confirmed", card = {}, reply = () => ({}) } = {}) {
  const file = "../app/review/page.tsx";
  const decisions = [],
    kept = {};
  const h = hookHarness(
    file,
    {
      ...stubImports(file),
      "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
      "../data": { dashboard: { meta: { ledger: { id: "fictional" }, accounts: {} } } },
      "../live/interaction": {
        useActionGuard: () => ({ begin: () => 0, unchanged: () => true, interaction: {} }),
      },
      "../ui": { Icon: "icon", dayLabel: (date) => date },
      "../../scripts/account-metadata.mjs": {
        reviewKeys: () => ({ drafts: "drafts", decisions: "decisions" }),
      },
      "../../scripts/ledger-modules.mjs": { hasExtension: () => false },
      "./api": { requestId: () => "request" },
      "./effect-action": { EffectAction: "button" },
      "../account-picker": { unsettledAccount: () => false },
      "./weekly-api": {
        reviewPost: async (path, action) => {
          decisions.push({ path, action });
          return reply(action);
        },
      },
    },
    {
      location: { pathname: "/expenses/review/", search: "", hash: "" },
      localStorage: {
        getItem: () => null,
        setItem: (key, value) => (kept[key] = JSON.parse(value)),
        removeItem: (key) => delete kept[key],
      },
    },
  );
  const entry = {
    id: "fictional-repayment",
    version: "v1",
    account: "Assets:Bank:Willow",
    date: "2026-10-25",
    status,
    postings: [],
    notes: [],
    sources: [],
  };
  const live = {
    data: {
      items: [
        { id: entry.id, kind: "doubt", important: true, entries: [entry], matches: [], ...card },
      ],
      entries: { [entry.id]: entry },
      decisions: {},
      history: [],
    },
    readTicket: 1,
    issued: { current: 1 },
    receipts: { read: () => ({}), keep() {} },
  };
  h.render(({ EntryReview }) => EntryReview({ live }));
  const find = (filter) => nodes(h.current).find(filter);
  return {
    h,
    decisions,
    kept,
    find,
    button: (text) => find((n) => n.type === "button" && n.props.children === text),
  };
}

test("Review leaves text drops to the browser and handles JSON file drops", async () => {
  const { h, decisions } = reviewCardHarness();
  try {
    let cancelled = false;
    const drop = (files) =>
      h.current.props.onDrop({
        dataTransfer: { files },
        preventDefault: () => (cancelled = true),
      });
    drop([]);
    assert.equal(cancelled, false);
    drop([{ text: async () => JSON.stringify({ reviewVersion: 2 }) }]);
    assert.equal(cancelled, true);
    await h.settle();
    assert.equal(decisions[0].path, "review/import-preview");
  } finally {
    h.close();
  }
});

test("reviewing repayment details shows the saved notice with a check icon", async () => {
  const { h, decisions, find, button } = reviewCardHarness();
  try {
    button("Add details").props.onClick();
    h.render();
    find((node) => node.type === "textarea").props.onChange({
      target: { value: "Shared supplies" },
    });
    h.render();
    button("Send details for review").props.onClick();
    await h.settle();
    assert.equal(decisions[0].action.decision.notes, "Shared supplies");
    const notice = find((node) => node.props?.className?.includes("review-notice"));
    assert.match(notice.props.className, /live-success/);
    assert.ok(nodes(notice).some((node) => node.type === "icon" && node.props.name === "check"));
  } finally {
    h.close();
  }
});

test("an entry reopened before Review reads again goes on from the follow-up just saved", async () => {
  const { h, decisions, kept, find } = reviewCardHarness({
    status: "pending",
    card: {
      kind: "pending",
      pendingReason: "No category yet",
      canConfirm: false,
      reviewAccount: "Expenses:Food",
    },
    reply: ({ entry_id, versions }) => ({
      changes: [{ entry_id, before_version: versions[entry_id], after_version: "v2" }],
    }),
  });
  const press = (text) => {
    const button = find(
      (n) => n.type === "button" && [n.props.children].flat().some((child) => child === text),
    );
    assert.ok(button, text);
    button.props.onClick?.({ currentTarget: {} });
    h.render();
  };
  const notes = () => find((n) => n.props?.["aria-label"] === "Notes (optional)");
  const type = (value) => {
    notes().props.onChange({ target: { value } });
    h.render();
  };
  const sent = () => decisions.at(-1).action.versions["fictional-repayment"];
  try {
    press("Choose a category");
    type("Which shop was this?");
    press("Ask the weekly reviewer");
    await h.settle();
    assert.equal(sent(), "v1");
    assert.ok(!notes(), "The dialog closes on its own save");
    // Review still shows the row it read before that save.
    press("Choose a category");
    type("It was the corner shop.");
    assert.equal(kept.drafts["fictional-repayment"].version, "v2");
    press("Ask the weekly reviewer");
    await h.settle();
    assert.equal(sent(), "v2");
  } finally {
    h.close();
  }
});

test("words typed while a follow-up saves are kept and go on from it", async () => {
  const saving = deferred();
  const { h, kept, find, button } = reviewCardHarness({
    status: "pending",
    card: {
      kind: "pending",
      pendingReason: "No category yet",
      canConfirm: false,
      reviewAccount: "Expenses:Food",
    },
    reply: () => saving.promise,
  });
  const notes = () => find((n) => n.props?.["aria-label"] === "Notes (optional)");
  try {
    button("Choose a category").props.onClick();
    h.render();
    notes().props.onChange({ target: { value: "Which shop?" } });
    h.render();
    button("Ask the weekly reviewer").props.onClick({ currentTarget: {} });
    h.render();
    notes().props.onChange({ target: { value: "Which shop? And which day?" } });
    saving.resolve({
      changes: [{ entry_id: "fictional-repayment", before_version: "v1", after_version: "v2" }],
    });
    await h.settle();
    const draft = kept.drafts["fictional-repayment"];
    assert.deepEqual([draft.notes, draft.version], ["Which shop? And which day?", "v2"]);
  } finally {
    h.close();
  }
});
