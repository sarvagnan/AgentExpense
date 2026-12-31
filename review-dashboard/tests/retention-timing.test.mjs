import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { deferred, hookHarness, jsx, nodes, stubImports } from "./hook-harness.mjs";

function component(file, name, dependencies, globals) {
  const imports = stubImports(file);
  for (const key of Object.keys(imports))
    if (
      /\/(retained-state|pending-actions|direct-writes|write-completion|retention-notice)$/.test(
        key,
      )
    )
      delete imports[key];
  const h = hookHarness(
    file,
    {
      ...imports,
      "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
      ...dependencies,
    },
    globals,
  );
  return {
    ...h,
    render: (props) => h.render((m) => m[name](props)),
    all: () => nodes(h.current),
  };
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
const weeklyStatus = { enabled: false, day: "Monday" };
const item = {
  id: "a".repeat(32),
  kind: "entry",
  description: "Willow lunch",
  removed_at: "2026-11-04",
  expires_at: "2026-11-11",
  files: [],
};
const ui = {
  PageHeader: "header",
  Icon: "icon",
  Dialog: "dialog",
  plural: (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`,
};
const buttons = (h) => h.all().filter((n) => n.type === "button");
const button = (h, text) => buttons(h).find((n) => n.props.children === text);
test("Trash late list cannot resurrect a restored item", async () => {
  let read = 0;
  const old = deferred();
  const h = component("../app/live/retention.tsx", "default", {
    "./interaction": "actual",
    "./api": {
      json,
      request: async (path) =>
        path === "trash" ? (++read === 2 ? old.promise : { items: read === 1 ? [item] : [] }) : {},
    },
    "../date-time": { clientTime: () => ({}), formatTimestamp: (x) => x },
    "../data": { reloadData: async () => {} },
    "../ui": ui,
  });
  h.render();
  await h.settle();
  h.events.dispatchEvent(new Event("drafts-changed"));
  await h.settle();
  button(h, "Restore").props.onClick();
  await h.settle();
  assert.equal(button(h, "Restore"), undefined);
  old.resolve({ items: [item] });
  await h.settle();
  assert.equal(
    button(h, "Restore"),
    undefined,
    "A stale list must not overwrite the completed Restore",
  );
  h.close();
});
test("Trash Restore retries retain operation identity after a lost committed response", async () => {
  let listed = [item];
  const operations = [];
  const h = component("../app/live/retention.tsx", "default", {
    "./interaction": "actual",
    "./api": {
      json,
      request: async (path) => {
        if (path === "trash") return { items: listed };
        operations.push(path);
        listed = [];
        if (operations.length === 1) throw Error("Fictional response lost after commit");
        return {};
      },
    },
    "../date-time": { clientTime: () => ({}), formatTimestamp: (x) => x },
    "../data": { reloadData: async () => {} },
    "../ui": ui,
  });
  h.render();
  await h.settle();
  button(h, "Restore").props.onClick();
  await h.settle();
  assert.ok(button(h, "Restore"));
  button(h, "Restore").props.onClick();
  await h.settle();
  assert.equal(operations.length, 2);
  assert.equal(
    operations[1],
    operations[0],
    "The retry must replay its committed operation rather than trying to restore an item already gone",
  );
  assert.equal(button(h, "Restore"), undefined);
  h.close();
});
test("A committed retention result with stale dashboard data waits for an idempotent retry", async () => {
  let stale = true,
    reads = 0,
    changed = 0;
  const h = component("../app/live/retention-notice.tsx", "default", {
    "./api": { json, request: async () => (stale ? { data_stale: true } : {}) },
    "../date-time": { clientTime: () => ({}) },
    "../data": {
      reloadData: async () => {
        reads++;
      },
    },
  });
  h.events.addEventListener("drafts-changed", () => changed++);
  const body = { action: "delete", entry_id: "c".repeat(16) },
    id = "d".repeat(32);
  await assert.rejects(h.exports.retentionOperation(body, id), /saved.*dashboard.*refresh/i);
  assert.equal(
    reads,
    0,
    "An explicitly stale public snapshot must never be published as the completed action",
  );
  assert.equal(changed, 0);
  stale = false;
  await h.exports.retentionOperation(body, id);
  assert.equal(reads, 0, "A committed response does not reload the viewing data");
  assert.equal(
    changed,
    0,
    "The shared API completion path owns notifications; a wrapper must not duplicate them",
  );
});

test("Settings submits every edited field into the FIFO before a later action can overtake it", async () => {
  const held = deferred(),
    sent = [],
    changes = [],
    closed = [],
    limits = { delete_days: 7, trash_days: 7, saved_hours: 24 };
  const h = component("../app/settings-dialog.tsx", "BasicSettings", {
    "./data": {
      dashboard: {
        meta: {
          ledger: { id: "fictional", name: "Original", defaultCurrency: "INR", modules: {} },
          accounts: {},
        },
      },
      reloadData: async () => {},
    },
    "./live/api": {
      json,
      request: async (path) => {
        if (path === "settings/retention") return limits;
        if (path === "review/weekly?limit=1") return weeklyStatus;
        sent.push(path);
        if (path === "settings/name") return held.promise;
        return {};
      },
    },
    "./ui": {
      Dialog: "dialog",
      Icon: "icon",
      useDocumentScrollLock() {},
      useAppearance: () => ["light", () => {}],
      announce() {},
      plural: (n, word) => `${n} ${word}`,
    },
    "./live/interaction": "actual",
    "../../schema/currencies.json": ["INR", "EUR"],
    "./home-zone": { homeZones: () => ["Asia/Kolkata", "Asia/Tokyo"], zoneLabel: (zone) => zone },
    "./live/agent-status": { AgentNotice: "notice", agentIdentity: () => "" },
  });
  try {
    const props = {
      area: "ledger",
      onDirty: (dirty) => changes.push(dirty),
      onClose: () => closed.push(true),
      agent: { state: "ready" },
    };
    h.render(props);
    await h.settle();
    h.all()
      .find((n) => n.type === "input" && n.props.id === "settings-name")
      .props.onChange({ target: { value: "First name" } });
    h.all()
      .find((n) => n.type === "select" && n.props["aria-labelledby"] === "settings-currency-label")
      .props.onChange({ target: { value: "EUR" } });
    h.all()
      .find((n) => n.type === "select" && n.props.id === "settings-zone")
      .props.onChange({ target: { value: "Asia/Tokyo" } });
    await h.settle();
    const form = h.all().find((n) => n.type === "form");
    form.props.onChange();
    form.props.onSubmit({ preventDefault() {} });
    await h.settle();
    assert.deepEqual(
      sent,
      ["settings/name", "settings/default-currency", "settings/time-zone"],
      "Every request must enter the shared FIFO while the first reply is held",
    );
    h.document.dispatchEvent(new Event("pointerdown"));
    held.resolve({});
    await h.settle();
    assert.deepEqual(changes, [true, false], "Saved settings clear the section's unsaved flag");
    assert.deepEqual(closed, [], "Interacting during the save keeps Settings open");
  } finally {
    held.resolve({});
    await h.settle();
    h.close();
  }
});
test("Settings offers the weekly schedule only once the ledger's own value is read", async () => {
  const read = deferred(),
    sent = [];
  const h = component("../app/settings-dialog.tsx", "BasicSettings", {
    "./data": {
      dashboard: {
        meta: {
          // Published before the last save: the ledger already has the schedule on.
          ledger: { id: "fictional", name: "Willow", defaultCurrency: "INR", modules: {} },
          accounts: {},
        },
      },
    },
    "./live/api": {
      json,
      request: async (path, options) => {
        if (path === "review/weekly?limit=1") return read.promise;
        sent.push([path, JSON.parse(options.body).enabled]);
        return {};
      },
    },
    "./ui": { announce() {}, plural: (n, word) => `${n} ${word}` },
    "./live/interaction": "actual",
    "../../schema/currencies.json": ["INR"],
    "./live/agent-status": { agentIdentity: () => "" },
  });
  const props = { area: "schedule", onDirty() {}, onClose() {}, agent: { state: "ready" } };
  const weekly = () => h.all().find((n) => n.type === "input" && n.props.type === "checkbox");
  const save = () => h.all().find((n) => n.type === "button" && n.props.type === "submit");
  try {
    h.render(props);
    await h.settle();
    assert.deepEqual([weekly().props.disabled, save().props.disabled], [true, true]);
    read.resolve({ enabled: true, day: "Friday" });
    await h.settle();
    assert.deepEqual([weekly().props.disabled, weekly().props.checked], [false, true]);
    weekly().props.onChange({ target: { checked: false } });
    await h.settle();
    h.all()
      .find((n) => n.type === "form")
      .props.onSubmit({ preventDefault() {} });
    await h.settle();
    assert.deepEqual(sent, [["settings/weekly-review", false]]);
  } finally {
    h.close();
  }
});
const covered = {
  item_id: item.id,
  covered_dates: [{ id: "f".repeat(16), description: "Willow club", occurrence: "2026-10-15" }],
};
const coveredText =
  "Restored. Another payment already covers Willow club due 15 Oct 2026, so this one is no longer linked to that rule.";
const shown = (h) =>
  h
    .all()
    .filter((n) => n.type === "p")
    .map((n) => n.props.children);
test("Trash says when a restored payment is no longer linked to its rule", async () => {
  const h = component("../app/live/retention.tsx", "default", {
    "./interaction": "actual",
    "./api": {
      json,
      request: async (path) => (path === "trash" ? { items: [item] } : covered),
    },
    "../date-time": { clientTime: () => ({}), formatTimestamp: (x) => x },
    "../data": { reloadData: async () => {} },
    "../ui": { ...ui, dayLabel: () => "15 Oct 2026" },
  });
  h.render();
  await h.settle();
  button(h, "Restore").props.onClick();
  await h.settle();
  assert.ok(shown(h).includes(coveredText), JSON.stringify(shown(h)));
});
test("Restore from the notice says it too, and closes the notice otherwise", async () => {
  for (const [result, text] of [
    [covered, coveredText],
    [{ item_id: item.id }, null],
  ]) {
    const h = component(
      "../app/live/retention-notice.tsx",
      "RetentionNotice",
      {
        "./api": { json, request: async () => result },
        "../date-time": { clientTime: () => ({}) },
        "../ui": { ...ui, ErrorText: "error", dayLabel: () => "15 Oct 2026" },
      },
      { location: { pathname: "/journal/", search: "" } },
    );
    h.render();
    await h.settle();
    h.events.dispatchEvent(
      Object.assign(new Event("entry-trashed"), {
        detail: { item_id: item.id, description: item.description },
      }),
    );
    await h.settle();
    button(h, "Restore").props.onClick();
    await h.settle();
    if (!text) {
      assert.equal(h.all().length, 0);
      continue;
    }
    assert.ok(shown(h).includes(text), JSON.stringify(shown(h)));
    button(h, "Dismiss").props.onClick();
    await h.settle();
    assert.equal(h.all().length, 0);
  }
});
