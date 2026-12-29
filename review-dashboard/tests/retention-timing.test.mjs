import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((r, j) => {
    resolve = r;
    reject = j;
  });
  return { promise, resolve, reject };
};
const compile = (file) =>
  ts.transpileModule(
    readFileSync(new URL(file, import.meta.url), "utf8").replaceAll(
      "import.meta.env.BASE_URL",
      '"/"',
    ),
    {
      fileName: file,
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX,
      },
    },
  ).outputText;
function component(file, name, dependencies = {}) {
  const slots = [],
    effects = [];
  let index = 0,
    dirty = false,
    tree,
    props = {};
  const timers = new Map();
  let timer = 0;
  const different = (a, b) =>
    !a || !b || a.length !== b.length || a.some((v, i) => !Object.is(v, b[i]));
  const react = {
    useState(initial) {
      const i = index++;
      slots[i] ??= { value: typeof initial === "function" ? initial() : initial };
      return [
        slots[i].value,
        (v) => {
          slots[i].value = typeof v === "function" ? v(slots[i].value) : v;
          dirty = true;
        },
      ];
    },
    useRef(initial) {
      return (slots[index++] ??= { current: initial });
    },
    useCallback(fn, deps) {
      const i = index++;
      if (!slots[i] || different(slots[i].deps, deps)) slots[i] = { deps, value: fn };
      return slots[i].value;
    },
    useEffect(fn, deps) {
      const i = index++;
      if (!slots[i] || different(slots[i].deps, deps)) {
        const old = slots[i];
        slots[i] = { deps };
        effects.push(() => {
          old?.cleanup?.();
          slots[i].cleanup = fn();
        });
      }
    },
    useContext(context) {
      return context && "value" in context ? context.value : null;
    },
  };
  const window = new EventTarget(),
    exports = {};
  const jsx = (type, props) => ({ type, props });
  const require = (key) => {
    if (key === "react") return react;
    if (key.endsWith("/write-completion")) {
      const result = {};
      vm.runInNewContext(compile("../app/live/write-completion.ts"), {
        exports: result,
        require: (key) =>
          key === "react"
            ? react
            : Object.entries(dependencies).find(([key]) => key.endsWith("/direct-writes"))?.[1] || {
                writeSnapshot: () => [],
              },
        window,
      });
      return result;
    }
    if (key === "react/jsx-runtime") return { jsx, jsxs: jsx, Fragment: "fragment" };
    if (key.endsWith("/retained-state") && dependencies[key]) return dependencies[key];
    if (key.endsWith("/retained-state"))
      return {
        useRetainedState: (_name, initial) => {
          const [value, set] = react.useState(initial);
          return [value, set, set];
        },
        clearRetained() {},
        retainedSnapshot: () => ({}),
        hasRetained: () => false,
      };
    if (key.endsWith("/pending-actions"))
      return { ActionFeedback: () => null, useWriteOwner: (key) => ({ id: key, key }) };
    if (key.endsWith("/direct-writes")) return dependencies[key] || { writeSnapshot: () => [] };
    if (key.endsWith("/interaction")) {
      const result = {};
      vm.runInNewContext(compile("../app/live/interaction.ts"), {
        exports: result,
        require,
        document: window,
      });
      return result;
    }
    if (key.endsWith("/retention-notice") && !(key in dependencies)) {
      if (dependencies["./live/retention"]) return dependencies["./live/retention"];
      const result = {};
      vm.runInNewContext(compile("../app/live/retention-notice.tsx"), {
        exports: result,
        require: (dep) => {
          if (dep === "./api")
            return Object.entries(dependencies).find(([k]) => k.endsWith("/api"))?.[1] || {};
          if (dep === "../date-time")
            return (
              Object.entries(dependencies).find(([k]) => k.endsWith("/date-time"))?.[1] || {
                clientTime: () => ({}),
              }
            );
          if (dep === "../ui")
            return Object.entries(dependencies).find(([k]) => k.endsWith("/ui"))?.[1] || {};
          return require(dep);
        },
        window,
        Event,
        CustomEvent,
        crypto,
        location: { pathname: "/" },
      });
      return result;
    }
    return dependencies[key] || {};
  };
  vm.runInNewContext(compile(file), {
    exports,
    require,
    window,
    Event,
    CustomEvent,
    AbortController,
    location: { search: "" },
    crypto,
    URLSearchParams,
    console,
    setInterval: (fn, ms) => {
      const id = ++timer;
      timers.set(id, { fn, ms });
      return id;
    },
    clearInterval: (id) => timers.delete(id),
    setTimeout: (fn, ms) => {
      const id = ++timer;
      timers.set(id, { fn: () => (timers.delete(id), fn()), ms });
      return id;
    },
    clearTimeout: (id) => timers.delete(id),
  });
  const render = () => {
    index = 0;
    dirty = false;
    tree = exports[name](props);
    while (effects.length) effects.shift()();
    return tree;
  };
  const walk = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap((n) => walk(n))
        : [node, ...walk(node.props?.children)];
  const all = () => walk(tree);
  return {
    window,
    react,
    exports,
    timers,
    render(value = props) {
      props = value;
      return render();
    },
    all,
    async settle() {
      for (let n = 0; n < 12; n++) {
        await new Promise((r) => setImmediate(r));
        if (dirty) render();
      }
    },
    unmount() {
      slots.forEach((s) => s?.cleanup?.());
    },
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
  h.window.dispatchEvent(new Event("drafts-changed"));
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
  h.unmount();
});
test("Trash Restore retries retain operation identity after a lost committed response", async () => {
  let listed = [item];
  const operations = [];
  const h = component("../app/live/retention.tsx", "default", {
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
  h.unmount();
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
  h.window.addEventListener("drafts-changed", () => changed++);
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
    "./owner-settings": { OwnerSettings: () => null },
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
    "./live/retention": {},
    "./live/agent-status": { AgentNotice: "notice", agentIdentity: () => "" },
    "./live/agent-sign-in": { AgentSignIn: "sign-in", signsInHere: () => false },
    "./live/update-notice": {
      UpdateNotice: "update",
      knownUpdateStatus: () => ({}),
      refreshUpdateStatus: async () => {},
    },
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
    await h.settle();
    const form = h.all().find((n) => n.type === "form");
    form.props.onChange();
    form.props.onSubmit({ preventDefault() {} });
    await h.settle();
    assert.deepEqual(
      sent,
      ["settings/name", "settings/default-currency"],
      "Both requests must enter the shared FIFO while the first reply is held",
    );
    h.window.dispatchEvent(new Event("pointerdown"));
    held.resolve({});
    await h.settle();
    assert.deepEqual(changes, [true, false], "Saved settings clear the section's unsaved flag");
    assert.deepEqual(closed, [], "Interacting during the save keeps Settings open");
  } finally {
    held.resolve({});
    await h.settle();
    h.unmount();
  }
});
