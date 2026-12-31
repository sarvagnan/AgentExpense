import test from "node:test";
import assert from "node:assert/strict";
import * as jsx from "react/jsx-runtime";
import { deferred, hookHarness } from "./hook-harness.mjs";
import { nextDueForPayment, ruleStatus, unbalancedAmounts } from "../scripts/recurring-ui.mjs";

function find(element, predicate) {
  if (Array.isArray(element)) return element.map((child) => find(child, predicate)).find(Boolean);
  if (!element?.props) return undefined;
  return predicate(element) ? element : find(element.props.children, predicate);
}

const postings = [
  { account: "Expenses:Club", amount: "20.00", commodity: "EUR" },
  { account: "Assets:Purse", amount: "-20.00", commodity: "EUR" },
];
const clubRule = {
  id: "f000000000000001",
  description: "Willow club",
  date: "2026-11-15",
  postings,
  notes: [],
  schedule: { every: "month", interval: 1, from: "2026-11-15" },
};
function editor(rule, operate, onClose = () => {}) {
  let revision = 0;
  const harness = hookHarness("../app/rule-editor.tsx", {
    "react/jsx-runtime": jsx,
    "./review/suggestion-diff": { SuggestionBanner: () => null },
    "./live/interaction": {
      useActionGuard: () => ({
        touch: () => {
          revision++;
        },
        begin: () => revision,
        unchanged: (ticket) => ticket === revision,
      }),
    },
    "./data": {
      dashboard: {
        meta: {
          accounts: { "Assets:Purse": { kind: "cash", currency: "EUR" } },
          ledger: { defaultCurrency: "EUR" },
        },
        transactions: [],
      },
    },
    "./date-time": { localDate: () => "2026-11-15" },
    "./ui": { Dialog: () => null, useDocumentScrollLock() {} },
    "./live/account-field": {},
    "../scripts/recurring-ui.mjs": {
      complexRule: (value) => value.postings.length > 2,
      unbalancedAmounts,
      mainPostings: () => [postings[0]],
      payer: () => postings[1],
      varyingDetails: () => undefined,
      ruleDestinations: () => ["Expenses:Club"],
    },
    "./live/rules-api": {
      useRuleOperation: () => ({ operate }),
    },
    "./account-picker": { AccountPicker: () => null, unsettledAccount: () => false },
  });
  const render = () =>
    harness.render(({ RuleEditor }) =>
      RuleEditor({
        rule,
        onClose,
        onSaved() {},
      }),
    );
  return { harness, render };
}
const submit = (tree) =>
  find(tree, (node) => node.type === "form").props.onSubmit({ preventDefault() {} });

test("the rule editor flags a schedule note beside Notes and submits other dates", async () => {
  const saved = [],
    request = deferred();
  let closed = false;
  const { harness, render } = editor(
    clubRule,
    (body) => {
      saved.push(body);
      return request.promise;
    },
    () => {
      closed = true;
    },
  );
  const notes = (tree) =>
    find(tree, (node) => node.type === "textarea" && node.props.id === "rule-notes");
  const first = notes(render());
  assert.ok(first, "The rule editor exposes a Notes field");
  first.props.onChange({ target: { value: "Next forecast renewal 17 Dec" } });
  const invalid = render();
  assert.equal(notes(invalid).props["aria-invalid"], true);
  const message = find(
    invalid,
    (node) => node.props.id === notes(invalid).props["aria-describedby"],
  );
  assert.equal(message.props.children, "Use Next date and Schedule for the next occurrence.");
  submit(invalid);
  assert.deepEqual(saved, []);
  notes(invalid).props.onChange({ target: { value: "price rises in March\npaid 12 Nov by cash" } });
  const valid = render();
  assert.equal(notes(valid).props["aria-invalid"], false);
  submit(valid);
  assert.deepEqual(Array.from(saved[0].rule.notes), [
    "price rises in March",
    "paid 12 Nov by cash",
  ]);
  notes(valid).props.onChange({ target: { value: "price rises in April" } });
  request.resolve(true);
  await harness.settle();
  assert.equal(closed, false);
  assert.equal(notes(harness.current).props.value, "price rises in April");
});

test("a split rule saves its edited postings and sources, once they balance", () => {
  const saved = [];
  const split = [
    { account: "Expenses:Club", amount: "15.00", commodity: "EUR", cost: null, notes: ["Fee"] },
    { account: "Expenses:Lessons", amount: "5.00", commodity: "EUR", cost: null },
    postings[1],
  ];
  const { render } = editor({ ...clubRule, postings: split, evidence: ["Leaflet"] }, (body) => {
    saved.push(body);
    return Promise.resolve(false);
  });
  const part = (tree, name) => find(tree, (node) => node.type?.name === name).props;
  part(render(), "PostingRows").onChange([split[0], { ...split[1], amount: "7" }, split[2]]);
  let tree = render();
  assert.deepEqual(Array.from(part(tree, "PostingRows").leftOver[0]), ["EUR", 2]);
  submit(tree);
  assert.equal(saved.length, 0, "Unbalanced postings are not sent");
  part(tree, "PostingRows").onChange([
    split[0],
    { ...split[1], amount: "7" },
    { ...split[2], amount: "-22" },
  ]);
  part(render(), "Sources").onType("Lease, page 2");
  tree = render();
  submit(tree);
  const { rule } = saved[0];
  assert.deepEqual(
    Array.from(rule.postings, (p) => p.amount),
    ["15.00", "7.00", "-22.00"],
  );
  assert.deepEqual(Array.from(rule.postings[0].notes), ["Fee"]);
  assert.deepEqual(Array.from(rule.evidence), ["Leaflet", "Lease, page 2"]);
});

test("costs balance in the currency they are paid in", () => {
  const units = { account: "Assets:Fund", amount: "2.5", commodity: "UNITS" };
  const paid = { account: "Assets:Purse", amount: "-25.00", commodity: "EUR" };
  const cost = (amount, per) => ({ amount, commodity: "EUR", per });
  assert.deepEqual(unbalancedAmounts([{ ...units, cost: cost("10.00", "unit") }, paid]), []);
  assert.deepEqual(unbalancedAmounts([{ ...units, cost: cost("25.00", "total") }, paid]), []);
  assert.deepEqual(unbalancedAmounts([{ ...units, cost: cost("24.00", "total") }, paid]), [
    ["EUR", -1],
  ]);
});

test("a late payment for an earlier due date leaves the next one unpaid", () => {
  const late = {
    ...clubRule,
    next_due: "2026-11-15",
    payments: [
      { id: "1", date: "2026-11-18", rule: { id: clubRule.id, occurrence: "2026-10-15" } },
    ],
  };
  assert.equal(ruleStatus(late, "2026-11-20"), "overdue");
  assert.equal(nextDueForPayment(late, "2026-11-16"), "2026-12-15");
});
