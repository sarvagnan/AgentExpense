// Run real hook code with controlled effects, clocks and deferred I/O.
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

export function stubImports(file) {
  const source = ts.createSourceFile(
    file,
    readFileSync(new URL(file, import.meta.url), "utf8"),
    ts.ScriptTarget.Latest,
  );
  return Object.fromEntries(
    source.statements
      .filter(ts.isImportDeclaration)
      .map(({ moduleSpecifier }) => moduleSpecifier.text)
      .filter((name) => name !== "react")
      .map((name) => [name, {}]),
  );
}

export const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};
function loadModule(file, scope) {
  const exports = {};
  const source = ts.transpileModule(
    readFileSync(new URL(file, import.meta.url), "utf8").replaceAll(
      "import.meta.env.BASE_URL",
      JSON.stringify("/expenses/"),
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
  vm.runInNewContext(source, { ...scope, exports });
  return exports;
}

export function hookHarness(file, dependencies = {}, globals = {}) {
  const effects = [],
    timers = new Map();
  let slots = [],
    index = 0,
    sequence = 0,
    time = 0,
    dirty = false,
    renderHook,
    current;
  const changed = (a, b) => !a || a.length !== b.length || a.some((x, i) => !Object.is(x, b[i]));
  const hooks = {
    useState(initial) {
      const i = index++;
      const mount = slots;
      const slot = (slots[i] ??= { value: typeof initial === "function" ? initial() : initial });
      slot.set ??= (value) => {
        if (mount !== slots) return;
        const next = typeof value === "function" ? value(slot.value) : value;
        if (!Object.is(next, slot.value)) {
          slot.value = next;
          dirty = true;
        }
      };
      return [slot.value, slot.set];
    },
    useRef(initial) {
      const i = index++;
      return (slots[i] ??= { current: initial });
    },
    useId() {
      return `test-id-${index++}`;
    },
    useEffect(fn, deps) {
      const i = index++;
      if (!slots[i] || changed(slots[i].deps, deps)) {
        const old = slots[i];
        slots[i] = { deps };
        effects.push(() => {
          old?.cleanup?.();
          slots[i].cleanup = fn();
        });
      }
    },
    useMemo(fn, deps) {
      const i = index++;
      if (!slots[i] || changed(slots[i].deps, deps)) slots[i] = { deps, value: fn() };
      return slots[i].value;
    },
    useCallback(fn, deps) {
      return hooks.useMemo(() => fn, deps);
    },
    // Calls the function of the latest render, as React does.
    useEffectEvent(fn) {
      const i = index++;
      slots[i] ??= { call: (...args) => slots[i].fn(...args) };
      slots[i].fn = fn;
      return slots[i].call;
    },
    // The harness exercises effects and I/O, with rendering at one priority.
    useDeferredValue(value) {
      return value;
    },
    memo(component) {
      return component;
    },
    useLayoutEffect(fn, deps) {
      return hooks.useEffect(fn, deps);
    },
    // A test passes a context as {value}; without one a component reads null, as with no provider.
    useContext(context) {
      return context && "value" in context ? context.value : null;
    },
    useSyncExternalStore(_subscribe, getSnapshot) {
      return getSnapshot();
    },
    Component: class Component {
      constructor(props) {
        this.props = props;
      }
      setState(update) {
        this.state = {
          ...this.state,
          ...(typeof update === "function" ? update(this.state) : update),
        };
      }
    },
    StrictMode({ children }) {
      return children;
    },
    lazy(load) {
      return load;
    },
    Suspense({ children }) {
      return children;
    },
  };
  const schedule = (fn, delay, interval = false) => {
    const id = ++sequence;
    timers.set(id, { fn, at: time + delay, delay, interval });
    return id;
  };
  const events = new EventTarget(),
    document = new EventTarget();
  document.hidden = false;
  const exports = loadModule(file, {
    URLSearchParams,
    location: { search: "" },
    AbortController,
    Headers,
    DOMException,
    Event,
    CustomEvent,
    crypto: globalThis.crypto,
    window: events,
    document,
    navigator: { language: "en-US" },
    setTimeout: (fn, delay) => schedule(fn, delay),
    setInterval: (fn, delay) => schedule(fn, delay, true),
    clearTimeout: (id) => timers.delete(id),
    clearInterval: (id) => timers.delete(id),
    ...globals,
    require: function requireModule(name) {
      if (name === "react") return hooks;
      if (name.endsWith(".css") && !(name in dependencies)) return {};
      if (name.endsWith("/first-run-state") && !(name in dependencies)) {
        return loadModule("../app/first-run-state.ts", {
          window: globals.window || events,
          localStorage: globals.localStorage,
          URLSearchParams,
          require: (dep) =>
            dep === "./data"
              ? Object.entries(dependencies).find(([key]) => key.endsWith("/data"))?.[1] || {
                  dashboard: { transactions: [], meta: { ledger: { id: "" }, accounts: {} } },
                }
              : requireModule(dep),
        });
      }
      if (
        name.endsWith("/entry-links") &&
        (!(name in dependencies) || !Object.keys(dependencies[name] || {}).length)
      ) {
        return loadModule("../app/entry-links.ts", {
          require: (dep) => {
            if (dep === "./data")
              return (
                Object.entries(dependencies).find(([key]) => key.endsWith("/data"))?.[1] || {
                  dashboard: { transactions: [] },
                }
              );
            if (dep === "./date-time")
              return (
                Object.entries(dependencies).find(([key]) => key.endsWith("/date-time"))?.[1] || {
                  localDate: () => "2026-11-01",
                }
              );
            return requireModule(dep);
          },
        });
      }
      if (name.endsWith("/ledger-check-banner") && !(name in dependencies)) {
        return loadModule("../app/live/ledger-check-banner.tsx", {
          require: (dep) =>
            dep === "../ui"
              ? Object.entries(dependencies).find(([key]) => key.endsWith("/ui"))?.[1] || {
                  Icon: "icon",
                }
              : requireModule(dep),
        });
      }
      if (
        name.endsWith("/retention-notice") &&
        (!(name in dependencies) || !Object.keys(dependencies[name] || {}).length)
      ) {
        return loadModule("../app/live/retention-notice.tsx", {
          window: events,
          Event,
          CustomEvent,
          crypto: globalThis.crypto,
          location: globals.location || { pathname: "/" },
          require: (dep) => {
            if (dep === "./api")
              return Object.entries(dependencies).find(([key]) => key.endsWith("/api"))?.[1] || {};
            if (dep === "../date-time")
              return (
                Object.entries(dependencies).find(([key]) => key.endsWith("/date-time"))?.[1] || {
                  clientTime: () => ({}),
                }
              );
            if (dep === "../ui")
              return (
                Object.entries(dependencies).find(([key]) => key.endsWith("/ui"))?.[1] || {
                  Icon: "icon",
                }
              );
            return requireModule(dep);
          },
        });
      }
      if (name.endsWith("/write-completion") && !(name in dependencies)) {
        return loadModule("../app/live/write-completion.ts", {
          require: (name) =>
            name === "react"
              ? hooks
              : Object.entries(dependencies).find(([key]) =>
                  key.endsWith("/direct-writes"),
                )?.[1] || { writeSnapshot: () => [] },
          window: events,
        });
      }
      if (name.endsWith("/interaction") && dependencies[name] === "actual")
        return loadModule("../app/live/interaction.ts", {
          document: globals.document ?? document,
          require: requireModule,
        });
      if (name.endsWith("/direct-writes") && !(name in dependencies))
        return {
          subscribeWrites: () => () => {},
          writeSnapshot: () => [],
          retryWrite: async () => undefined,
          enqueueWrite: (_path, _options, send) => send(),
          committedResult: (_path, send) => send(),
        };
      if (name.endsWith("/pending-actions") && !(name in dependencies))
        return { ActionFeedback: () => null, useWriteOwner: (key) => ({ id: key, key }) };
      if (
        name.endsWith("/edit-recovery") &&
        (!(name in dependencies) || dependencies[name] === "actual")
      ) {
        return loadModule("../app/live/edit-recovery.ts", {
          sessionStorage: globals.sessionStorage,
          crypto: globalThis.crypto,
          require: requireModule,
        });
      }
      if (name.endsWith("/retained-state") && dependencies[name] === "actual") {
        return loadModule("../app/live/retained-state.ts", {
          sessionStorage: globals.sessionStorage,
          window: events,
          setTimeout: (fn, delay) => schedule(fn, delay),
          clearTimeout: (id) => timers.delete(id),
          require: (name) => (name === "react" ? hooks : dependencies["../data"]),
        });
      }
      if (name.endsWith("/retained-state") && !(name in dependencies))
        return {
          useRetainedState: (_name, initial) => {
            const [value, set] = hooks.useState(initial);
            return [value, set, set];
          },
          clearRetained() {},
          retainedSnapshot: () => ({}),
          clearRetainedPrefix() {},
          hasRetained: () => false,
        };
      if (name in dependencies) return dependencies[name];
      throw Error(`Missing test dependency ${name} for ${file}`);
    },
  });
  function render(fn = renderHook) {
    renderHook = fn;
    index = 0;
    dirty = false;
    current = fn(exports);
    while (effects.length) effects.shift()();
    return current;
  }
  async function settle() {
    for (let n = 0; n < 20; n++) {
      await new Promise((resolve) => setImmediate(resolve));
      if (dirty) render();
    }
  }
  async function advance(ms) {
    const end = time + ms;
    for (;;) {
      const due = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      const [id, timer] = due;
      time = timer.at;
      if (timer.interval) timer.at += timer.delay;
      else timers.delete(id);
      timer.fn();
      await settle();
    }
    time = end;
    await settle();
  }
  return {
    exports,
    render,
    settle,
    advance,
    events,
    document,
    timers,
    get current() {
      return current;
    },
    close() {
      for (const slot of slots) slot?.cleanup?.();
      slots = [];
      dirty = false;
    },
  };
}

export const jsx = (type, props) => ({ type, props });

export function nodes(node) {
  if (!node || typeof node !== "object") return [];
  if (Array.isArray(node)) return node.flatMap(nodes);
  return [node, ...nodes(node.props?.children)];
}

export function storageOf(values = new Map()) {
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
}

export function apiClient(fetch, directWrites) {
  return hookHarness(
    "../app/live/api.ts",
    {
      "../date-time": { clientTime: () => ({}) },
      ...(directWrites === undefined ? {} : { "./direct-writes": directWrites }),
    },
    { Date, Error, fetch },
  );
}

export function rulesHarness(api) {
  return hookHarness("../app/live/rules-api.ts", {
    "../data": { reloadData: async () => {} },
    "./add-patterns": { fetchAddPatterns: async () => ({ rules: [] }) },
    "../date-time": { clientTime: () => ({}) },
    "./use-drafts": { draftsChanged() {} },
    "./api": api,
  });
}
