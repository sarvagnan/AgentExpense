import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { hookHarness, deferred, stubImports } from "./hook-harness.mjs";
const text = (node) =>
  node == null || typeof node === "boolean"
    ? ""
    : typeof node !== "object"
      ? String(node)
      : Array.isArray(node)
        ? node.map(text).join("")
        : text(node.props?.children);
const nodes = (node) =>
  !node || typeof node !== "object"
    ? []
    : Array.isArray(node)
      ? node.flatMap(nodes)
      : [node, ...nodes(node.props?.children)];
for (const outcome of ["failed", "saved"])
  test(`A’s late ${outcome} Review notice never appears in B’s decision form`, async () => {
    const held = deferred(),
      stored = new Map(),
      entry = (id) => ({
        id,
        version: "version-" + id,
        description: "Entry " + id,
        date: "2026-11-01",
        accountLabel: "Willow",
        currency: "USD",
        amount: "12.00",
        sources: [],
        notes: [],
        postings: [],
      }),
      a = entry("a"),
      b = entry("b");
    const data = {
      count: 2,
      important: 0,
      entries: { a, b },
      export_entries: { a, b },
      accounts: ["Expenses:Food"],
      history: [],
      decisions: {},
      items: [a, b].map((entry) => ({
        kind: "pending",
        important: false,
        reason: "Choose category",
        entries: [entry],
      })),
    };
    const jsx = (type, props) => ({ type, props });
    const h = hookHarness(
      "../app/review/page.tsx",
      {
        "../live/api": { request: async () => data },
        "../live/interaction": {
          useActionGuard: () => ({ begin: () => 0, unchanged: () => true, interaction: {} }),
        },
        "../data": {
          dashboard: { meta: { ledger: { id: "fictional" } } },
          reloadData: async () => {},
        },
        "../../scripts/account-metadata.mjs": {
          reviewKeys: () => ({ drafts: "drafts", decisions: "decisions" }),
        },
        "../ui": {
          Dialog: "dialog",
          Icon: "icon",
          PageHeader: "header",
          dayLabel: (x) => x,
          money: (x) => x,
          evidenceHref: () => null,
          EvidenceName: "source",
        },
        "../date-time": { formatTimestamp: (x) => x },
        "./api": { postReview: () => held.promise, requestId: () => "request-a" },
        "../styles/server-review.css": {},
        "../../scripts/ledger-modules.mjs": { hasExtension: () => false },
        "../../scripts/formatting.mjs": { commodityAmount: (x) => x },
        "./fuel-log": {},
        "./weekly": {},
        "./weekly-history": { ReviewEvents: "review-events" },
        "../../scripts/review-export.mjs": { reviewExportRows: () => [] },
        "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
      },
      {
        localStorage: {
          getItem: (key) => stored.get(key) || null,
          setItem: (key, value) => stored.set(key, value),
          removeItem: (key) => stored.delete(key),
        },
      },
    );
    try {
      h.render((m) => m.EntryReview({ live: { data, error: "", refresh: async () => data } }));
      const open = (id) => {
        const row = nodes(h.current).find(
          (node) =>
            node.props?.className === "review-rest-row" && text(node).includes("Entry " + id),
        );
        nodes(row)
          .find((node) => node.type === "button")
          .props.onClick();
      };
      open("a");
      await h.settle();
      nodes(h.current)
        .find((node) => node.type === "button" && node.props.children === "Mark for Follow-up")
        .props.onClick();
      await h.settle();
      open("b");
      await h.settle();
      if (outcome === "failed") held.reject(Error("A’s private failure reason"));
      else held.resolve({ audit_id: "saved-a" });
      await h.settle();
      const dialog = nodes(h.current).find((node) => node.type === "dialog");
      assert.equal(dialog.props.title, "Review Entry b");
      assert.ok(
        !text(dialog).includes(
          outcome === "failed" ? "A’s private failure reason" : "Marked for follow-up.",
        ),
      );
    } finally {
      h.close();
    }
  });

test("Pending dialog prefills and bulk selection responds while the save is held", async () => {
  const held = deferred();
  const sent = [];
  const file = "../app/review/page.tsx";
  const jsx = (type, props) => ({ type, props });
  const makeItem = (id, canConfirm) => ({
    id,
    kind: "pending",
    important: false,
    canConfirm,
    reason: canConfirm ? "Waiting for a statement" : "Category not chosen",
    pendingReason: canConfirm ? "Waiting for a statement" : "Category not chosen",
    entries: [
      {
        id,
        version: `version-${id}`,
        description: `Entry ${id}`,
        date: "2026-11-01",
        accountLabel: "Willow",
        currentAccount: canConfirm ? "Expenses:Food" : "Expenses:Uncategorized",
        currency: "USD",
        amount: "12.00",
        status: "pending",
        sources: [],
        notes: ["Wait until the statement shows the charge."],
      },
    ],
  });
  const important = { ...makeItem("d", true), kind: "doubt", important: true };
  const items = [important, makeItem("a", true), makeItem("b", false), makeItem("c", true)];
  const data = {
    items,
    count: 4,
    important: 1,
    entries: Object.fromEntries(items.map((item) => [item.id, item.entries[0]])),
    decisions: {
      a: {
        status: "followup",
        account: "Expenses:Other",
        label: "Suggested label",
        notes: "Check the purchase",
      },
    },
    accounts: ["Expenses:Food"],
    history: [],
  };
  const h = hookHarness(
    file,
    {
      ...stubImports(file),
      "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
      "../live/interaction": {
        useActionGuard: () => ({ begin: () => 0, unchanged: () => true, interaction: {} }),
      },
      "../live/pending-actions": { PendingLabel: "pending-label", ActionFeedback: "feedback" },
      "../data": { dashboard: { meta: { ledger: { id: "fictional" } } } },
      "../../scripts/account-metadata.mjs": {
        reviewKeys: () => ({ drafts: "drafts", decisions: "decisions" }),
      },
      "../../scripts/ledger-modules.mjs": { hasExtension: () => false },
      "../../scripts/formatting.mjs": { commodityAmount: (x) => x },
      "../ui": { Dialog: "dialog", dayLabel: (x) => x },
      "./api": {
        requestId: () => "pending-request",
        postReview: (_path, body) => {
          sent.push(body);
          return held.promise;
        },
      },
    },
    { localStorage: { getItem: () => null, setItem() {}, removeItem() {} } },
  );
  try {
    const read = () => nodes(h.current);
    const control = (label) => read().find((node) => node.props?.["aria-label"] === label);
    const button = (label) => read().find((node) => node.type === "button" && text(node) === label);
    const check = async (id, checked) => {
      control(`Select Entry ${id}`).props.onChange({ target: { checked } });
      await h.settle();
    };
    h.render((m) => m.EntryReview({ live: { data, refresh: async () => data } }));
    const first = read().find(
      (node) => node.props?.className === "review-rest-row" && text(node).includes("Entry a"),
    );
    nodes(first)
      .find((node) => node.type === "button" && text(node) === "Review")
      .props.onClick();
    await h.settle();
    const dialog = read().find((node) => node.type === "dialog");
    assert.equal(dialog.props.subtitle, "Waiting for a statement");
    assert.equal(control("Ledger account").props.value, "Expenses:Food");
    assert.equal(control("Label (optional)").props.value, "Entry a");
    assert.equal(control("Existing note").props.value, items[1].entries[0].notes[0]);
    assert.equal(control("Notes (optional)").props.value, "");
    assert.ok(text(dialog).includes("Follow-up · Check the purchase"));
    assert.equal(nodes(dialog).find((node) => node.props.type === "submit").props.disabled, false);
    dialog.props.onClose();
    await h.settle();
    assert.equal(control("Select Entry d"), undefined);
    read()
      .find((node) => node.type === "label" && text(node).trim() === "Select all pending")
      .props.children[0].props.onChange();
    await h.settle();
    for (const id of ["a", "b", "c"])
      assert.equal(control(`Select Entry ${id}`).props.checked, true);
    assert.equal(button("Confirm selected").props.disabled, true);
    await check("b", false);
    await check("c", false);
    await check("a", true);
    assert.equal(button("Confirm selected").props.disabled, false);
    await check("b", true);
    assert.equal(button("Confirm selected").props.disabled, true);
    button("Keep selected as is").props.onClick();
    await h.settle();
    assert.equal(button("Keep selected as is").props.children.props.pending, true);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].action, "keep-pending");
    assert.deepEqual([...sent[0].entry_ids], ["a", "b"]);
    await check("c", true);
    held.resolve({ changes: [{ entry_id: "a" }], refused_entries: { b: "Entry changed." } });
    await h.settle();
    assert.equal(control("Select Entry a").props.checked, false);
    assert.equal(control("Select Entry c").props.checked, true);
    assert.equal(button("Confirm selected").props.disabled, false);
    assert.ok(text(h.current).includes("Entry b. Entry changed."));
  } finally {
    h.close();
  }
});
