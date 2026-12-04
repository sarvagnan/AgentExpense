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
const receiptStore = (saved = {}) => ({ read: () => saved, keep: (next) => void (saved = next) });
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
      h.render((m) =>
        m.EntryReview({
          live: { data, error: "", refresh: async () => data, receipts: receiptStore() },
        }),
      );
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

async function checkPendingReceipt(action) {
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
    const issued = { current: 1 },
      receipts = receiptStore();
    const renderReview = (snapshot, readTicket = 1, error = "") =>
      h.render((m) =>
        m.EntryReview({ live: { data: snapshot, issued, receipts, readTicket, error } }),
      );
    const read = () => nodes(h.current);
    const control = (label) => read().find((node) => node.props?.["aria-label"] === label);
    const button = (label) => read().find((node) => node.type === "button" && text(node) === label);
    const check = async (id, checked) => {
      control(`Select Entry ${id}`).props.onChange({ target: { checked } });
      await h.settle();
    };
    renderReview(data);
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
    const keep = action === "keep-pending";
    const submit = keep ? "Keep selected as is" : "Confirm selected";
    if (!keep) await check("b", false);
    button(submit).props.onClick();
    await h.settle();
    assert.equal(button(submit).props.children.props.pending, true);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].action, action);
    assert.deepEqual([...sent[0].entry_ids], keep ? ["a", "b"] : ["a"]);
    await check("c", true);
    issued.current = 3;
    held.resolve({
      changes: [{ entry_id: "a", before_version: "version-a" }],
      refused_entries: keep ? { b: "Entry changed." } : {},
    });
    await h.settle();
    assert.equal(
      control("Select Entry a"),
      undefined,
      "The held projection cannot keep a saved row",
    );
    assert.ok(text(h.current).includes("3 waiting"));
    assert.equal(control("Select Entry c").props.checked, true);
    assert.equal(button("Confirm selected").props.disabled, false);
    if (keep) assert.ok(text(h.current).includes("Entry b. Entry changed."));
    renderReview(data, 1, "Review details failed.");
    assert.ok(text(h.current).includes("Review details failed."));
    assert.equal(control("Select Entry a"), undefined, "Failed details cannot revive a saved row");
    assert.equal(control("Select Entry b").props.checked, false);
    assert.ok(text(h.current).includes("3 waiting"));
    const newer = makeItem("a", true);
    newer.entries[0].version = "new-version-a";
    renderReview({ ...data, items: [...items, newer] });
    assert.ok(control("Select Entry a"), "Hiding a saved version must leave a newer one visible");
    const confirmed = { ...data, items: items.filter((item) => item.id !== "a") };
    renderReview(confirmed, 2);
    await h.settle();
    renderReview(data, 3);
    assert.equal(
      control("Select Entry a"),
      undefined,
      "Two pre-receipt reads cannot revive a saved row",
    );
    h.close();
    renderReview(data, 3);
    await h.settle();
    assert.equal(
      control("Select Entry a"),
      undefined,
      "Switching sections cannot revive a saved row",
    );
    renderReview(confirmed, ++issued.current);
    await h.settle();
    assert.equal(control("Select Entry a"), undefined);
    renderReview(data, ++issued.current);
    assert.ok(control("Select Entry a"), "A restored pending version must return to Review");
  } finally {
    h.close();
  }
}

test("Pending dialog prefills and bulk selection responds while the save is held", () =>
  checkPendingReceipt("keep-pending"));
test("A pending confirmation stays hidden through pre-receipt reads until a fresh projection", () =>
  checkPendingReceipt("confirm-pending"));

for (const action of ["separate", "merge"]) {
  test(`A duplicate ${action} receipt hides only the saved pair and versions`, async () => {
    const file = "../app/review/page.tsx";
    const receipt = deferred();
    const jsx = (type, props) => ({ type, props });
    const entries = Object.fromEntries(
      ["a", "b", "c"].map((id) => [
        id,
        {
          id,
          version: `version-${id}`,
          description: `Entry ${id}`,
          date: "2026-11-01",
          amount: "12.00",
          currency: "USD",
          notes: [],
          sources: [],
        },
      ]),
    );
    const pair = (one, two) => ({
      id: `pair:${one.id}:${two.id}`,
      kind: "duplicate",
      important: true,
      entries: [one, two],
      kept_id: one.id,
    });
    const original = pair(entries.a, entries.b);
    const other = pair(entries.a, entries.c);
    const data = { items: [original, other], entries, decisions: {}, accounts: [], history: [] };
    const sent = [];
    const h = hookHarness(
      file,
      {
        ...stubImports(file),
        "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
        "../live/interaction": {
          useActionGuard: () => ({ begin: () => 0, unchanged: () => true, interaction: {} }),
        },
        "../data": { dashboard: { meta: { ledger: { id: "fictional" } } } },
        "../../scripts/account-metadata.mjs": {
          reviewKeys: () => ({ drafts: "drafts", decisions: "decisions" }),
        },
        "../../scripts/ledger-modules.mjs": { hasExtension: () => false },
        "../ui": { Dialog: "dialog", dayLabel: (date) => date },
        "../../scripts/formatting.mjs": { commodityAmount: (amount) => amount },
        "./api": {
          requestId: () => "pair-request",
          postReview: (_path, body) => {
            sent.push(body);
            return receipt.promise;
          },
        },
      },
      { localStorage: { getItem: () => null, setItem() {}, removeItem() {} } },
    );
    try {
      const issued = { current: 1 },
        receipts = receiptStore();
      const renderReview = (snapshot, readTicket = 1) =>
        h.render((m) => m.EntryReview({ live: { data: snapshot, issued, receipts, readTicket } }));
      const cards = () =>
        nodes(h.current).filter((node) => node.props?.["data-kind"] === "duplicate");
      const button = (parent, label) =>
        nodes(parent).find((node) => node.type === "button" && text(node) === label);
      renderReview(data);
      if (action === "merge") {
        button(cards()[0], "Same expense").props.onClick();
        await h.settle();
        const dialog = nodes(h.current).find((node) => node.type === "dialog");
        button(dialog, "Keep earlier entry").props.onClick();
      } else button(cards()[0], "These are separate").props.onClick();
      await h.settle();
      assert.equal(sent[0].action, action);
      assert.equal(button(cards()[0], "These are separate").props.disabled, true);
      issued.current = 3;
      receipt.resolve({
        changes: [{ entry_id: "a", other_id: "b", before_version: "hashed-pair-versions" }],
      });
      await h.settle();
      assert.equal(cards().length, 1, "Held details cannot keep the saved pair actionable");
      assert.equal(button(cards()[0], "These are separate").props.disabled, false);
      assert.ok(text(h.current).includes("1 waiting"));
      const caughtUp = { ...data, items: [other] };
      renderReview(caughtUp, 2);
      await h.settle();
      renderReview(data, 3);
      assert.equal(cards().length, 1, "Two pre-receipt reads cannot revive a settled pair");
      h.close();
      renderReview(data, 3);
      await h.settle();
      assert.equal(cards().length, 1, "Switching sections cannot revive a settled pair");
      renderReview(caughtUp, ++issued.current);
      await h.settle();
      assert.equal(cards().length, 1, "Fresh details omit the settled pair");
      renderReview(data, ++issued.current);
      assert.equal(
        cards().length,
        2,
        "A restored pair with the same versions must return to Review",
      );
      assert.equal(button(cards()[0], "These are separate").props.disabled, false);
      const updated = pair(entries.a, { ...entries.b, version: "new-version-b" });
      renderReview({ ...data, items: [updated, other] }, ++issued.current);
      assert.equal(cards().length, 2, "A later version of the pair remains reviewable");
    } finally {
      h.close();
    }
  });
}
