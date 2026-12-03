import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";
import { changedPaymentDay } from "../scripts/recurring-ui.mjs";

// The override runs this same regression against an archived application file.
const source = readFileSync(
  process.env.VARYING_CHOICE_SOURCE || new URL("../app/live/rule-guess.tsx", import.meta.url),
  "utf8",
);
const js = ts.transpileModule(source, {
  compilerOptions: {
    module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2022,
    jsx: ts.JsxEmit.ReactJSX,
  },
}).outputText;
test("Varying bill selection follows the new amount while the preview is still deferred", async () => {
  const slots = [],
    effects = [];
  let index = 0,
    dirty = false,
    tree;
  const react = {
    useMemo: (fn) => fn(),
    useState(initial) {
      const i = index++;
      slots[i] ??= { value: typeof initial === "function" ? initial() : initial };
      return [
        slots[i].value,
        (value) => {
          const next = typeof value === "function" ? value(slots[i].value) : value;
          if (!Object.is(next, slots[i].value)) {
            slots[i].value = next;
            dirty = true;
          }
        },
      ];
    },
    useEffect(fn, deps) {
      const i = index++;
      if (!slots[i] || deps.some((v, j) => v !== slots[i].deps[j])) {
        slots[i] = { deps };
        effects.push(fn);
      }
    },
  };
  const exports = {},
    jsx = (type, props) => ({ type, props });
  const dashboard = {
    meta: {
      ledger: { defaultCurrency: "INR", locale: "en" },
      accounts: { "Assets:Bank:Willow": { label: "Willow" } },
    },
  };
  const rule = { id: "willow", description: "Willow Energy", amount: "varies", version: "rule-v1" },
    result = {
      matches: [{ id: rule.id, matched_words: ["energy"] }],
      rule_id: rule.id,
      stamp: "v1",
    };
  let matchRequest;
  const dependencies = {
    react,
    "react/jsx-runtime": { jsx, jsxs: jsx },
    "../data": { dashboard },
    "../date-time": { localDate: () => "2026-11-02" },
    "../ui": { money: (n) => String(n), dayLabel: (x) => x },
    "./builder": { mentionsPoints: () => false },
    "./rules-api": {
      useRules: () => ({ data: { rules, stamp: "v1", defaultCurrency: "USD" }, ready: true }),
      rulesApi: { match: async () => result },
    },
    "../../scripts/recurring-ui.mjs": {
      changedPaymentDay,
      matchRules: () => result,
      ruleAmounts: () => ({ USD: "110.00" }),
      payer: () => ({ account: "Assets:Bank:Willow" }),
      textAmounts: (words) => [Number(words.match(/\d+(?:\.\d+)?/)[0])],
      paymentInPeriod: () => null,
      varyingAmountCheck: () => null,
    },
  };
  const rules = [rule];
  vm.runInNewContext(js, {
    exports,
    Intl,
    JSON,
    AbortController,
    navigator: { language: "en" },
    setTimeout: (fn) => {
      matchRequest = fn;
    },
    clearTimeout() {},
    require: (name) => dependencies[name] || {},
  });
  let text = "Willow Energy 2000",
    previewText = text;
  const sent = [];
  const walk = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(walk)
        : [node, ...walk(node.props?.children)];
  const render = () => {
    do {
      dirty = false;
      index = 0;
      const composer = {
        form: { text },
        previewText,
        built: { fields: {} },
        pending: [],
        interpretation: { busy: false },
        save: (body) => sent.push(body),
      };
      const aside = exports.RuleGuess({ composer, online: true });
      const card = walk(aside).find((node) => node.type === exports.RuleGuessChoice);
      const choice = card.type(card.props);
      tree = choice.type(choice.props);
    } while (dirty);
  };
  const bill = () =>
    walk(tree).filter((node) => node.type === "input" && node.props.type === "radio")[1];
  const flush = () => {
    while (effects.length) {
      effects.shift()();
      if (dirty) render();
    }
  };
  render();
  flush();
  assert.ok(bill(), "The pinned USD default makes the unmarked bill amount usable");
  bill().props.onChange();
  render();
  flush();
  assert.equal(bill().props.checked, true);
  text = "Willow Energy 125.25";
  render();
  // Chromium does not emit a change for an already checked radio. Keep the
  // old preview through the gesture and the Pay by input.
  const beforeGesture = bill().props.checked;
  if (!beforeGesture) {
    bill().props.onChange();
    render();
  }
  const payBy = () => walk(tree).find((node) => node.type === "input" && node.props.value === "");
  payBy().props.onChange({ target: { value: "2026-11-20" } });
  render();
  previewText = text;
  render();
  flush();
  matchRequest();
  await Promise.resolve();
  render();
  assert.equal(
    bill().props.checked,
    true,
    "Catching up the deferred preview must preserve Bill only",
  );
  assert.equal(
    beforeGesture,
    false,
    "The changed amount starts without a preselected payment decision",
  );
  const save = walk(tree).find(
    (node) => node.type === "button" && node.props.children === "Save bill",
  );
  assert.ok(save);
  assert.equal(save.props.disabled, false);
  save.props.onClick();
  assert.equal(sent[0].amount, "125.25");
  assert.equal(sent[0].pay_by, "2026-11-20");
  assert.equal(sent[0].stamp, "v1");
  assert.equal(sent[0].version, "rule-v1");
});
