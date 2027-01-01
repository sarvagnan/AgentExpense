import { execFileSync } from "node:child_process";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { createTestServer, sourceApplication } from "./test-isolation.mjs";
import test from "node:test";
import assert from "node:assert/strict";
import { hookHarness } from "./hook-harness.mjs";
import { loadPublishedData } from "./load-data.mjs";
import { buildData, buildLedger } from "./build-data.mjs";
import { entry as storeEntry, posting, rule as storeRule } from "./store-fixtures.mjs";
import {
  changedPaymentDay,
  complexRule,
  nextDueForPayment,
  occurrenceDate,
  matchRules,
  paymentInPeriod,
  periodFor,
  ruleAmounts,
  ruleStatus,
  statusLabel,
  textAmounts,
} from "../scripts/recurring-ui.mjs";
const accounts = {
  "Assets:Purse": { kind: "cash", currency: "EUR", label: "Purse", aliases: ["purse"] },
  "Expenses:Club": {},
};
const rule = (changes = {}) =>
  storeRule({
    description: "Willow club",
    date: "2026-11-15",
    postings: [posting("Expenses:Club", "20.00", "EUR"), posting("Assets:Purse", "-20.00", "EUR")],
    ...changes,
  });
function compareMatchers(rules, declarations, texts, locales = ["en-GB"]) {
  const today = "2026-11-02",
    currency = "EUR";
  const cases = locales.flatMap((locale) =>
    texts.map((text) => ({ rules, accounts: declarations, text, today, currency, locale })),
  );
  assert.ok(cases.length > 0);
  const expected = JSON.parse(
    execFileSync(
      process.env.VIRTUAL_ENV ? process.env.VIRTUAL_ENV + "/bin/python" : "python3",
      [
        "-c",
        "import json,sys;sys.path.insert(0,'scripts/ledger');from recurring import match_text; print(json.dumps([match_text(**case) for case in json.load(sys.stdin)]))",
      ],
      { cwd: new URL("../../", import.meta.url), input: JSON.stringify(cases), encoding: "utf8" },
    ),
  );
  const normalizeMatches = (matches) =>
    matches.map((match) => ({
      ...match,
      matched_amounts: match.matched_amounts.map((amount) => ({
        ...amount,
        amount: Number(amount.amount),
      })),
    }));
  const normalize = (result) => ({
    ...result,
    matches: normalizeMatches(result.matches),
    suggestions: normalizeMatches(result.suggestions),
  });
  for (const [i, { text, locale }] of cases.entries()) {
    const actual = matchRules(rules, text, declarations, today, currency, locale);
    assert.deepEqual(normalize(actual), normalize(expected[i]), locale + " " + text);
  }
}

test("instant matching agrees with the authoritative matcher across names, dates, ranking, currencies and lifecycles", () => {
  const rules = [
    rule(),
    rule({
      id: "f000000000000002",
      description: "Willow lessons",
      postings: [
        { account: "Expenses:Lessons", amount: "21.00", commodity: "EUR" },
        { account: "Assets:Purse", amount: "-21.00", commodity: "EUR" },
      ],
    }),
    rule({ id: "f000000000000003", description: "Paused thing", lifecycle: "paused" }),
  ];
  const examples = [
    "Willow 20 EUR",
    "Willow 20 eUr",
    "Willow, 20 EUR",
    "Willow mop 20",
    "20 EUR",
    "purse 20",
    "Willow purse 22 EUR",
    "Willow 01/11/2026",
    "Willow 1 nov",
    "Willow 2026-11-01",
    "Willow 20 USD",
    "Paused thing 20 EUR",
    "club 1 November 2026",
    "Willow 1. November 2026 20,50 EUR",
  ];
  compareMatchers(rules, accounts, examples, [
    "en-IN",
    "en-US",
    "en-GB",
    "de-DE",
    "ja-JP",
    "ko-KR",
    "vi-VN",
  ]);
});
test("only ledger currencies can be typed in mixed or lower case in a rule match", () => {
  for (const text of ["Willow mop 20", "Willow 20 eUr", "Willow 1 Jan 2027 20"]) {
    const found = matchRules([rule()], text, accounts, "2026-12-31", "EUR");
    assert.equal(found.rule_id, rule().id, text);
    assert.deepEqual(found.matches[0].matched_amounts, [{ amount: "20", currency: "EUR" }]);
  }
  for (const text of ["Willow 20 USD", "Willow 20 MOP"]) {
    const found = matchRules([rule()], text, accounts, "2027-01-01", "EUR");
    assert.equal(found.rule_id, null, text);
  }
});

test("short amounts survive stripped dates in locales without month words", () => {
  for (const locale of ["ja-JP", "ko-KR", "vi-VN"])
    for (const text of ["2026-11-01 50 USD", "rent, 50 VND"])
      assert.deepEqual(textAmounts(text, locale), [50], locale + ": " + text);
});

test("instant matching agrees on distinctive words: category groups, account kinds, shared names and the payer", () => {
  const groups = {
    ...accounts,
    "Assets:Bank:Alder": { kind: "bank", currency: "EUR", label: "Alder", aliases: ["alder"] },
    "Expenses:Insurance:Home": {},
    "Expenses:Insurance:Car": {},
  };
  const usual = (id, description, account, amount, pay = "Assets:Purse") =>
    rule({
      id,
      description,
      postings: [
        { account, amount, commodity: "EUR" },
        { account: pay, amount: "-" + amount, commodity: "EUR" },
      ],
    });
  const rules = [
    usual("f000000000000011", "Quill home insurance", "Expenses:Insurance:Home", "120.00"),
    usual(
      "f000000000000012",
      "Thistle car insurance",
      "Expenses:Insurance:Car",
      "64.00",
      "Assets:Bank:Alder",
    ),
    usual("f000000000000013", "Hawthorn dues", "Expenses:Clubs:Dues", "30.00"),
    usual("f000000000000014", "Hawthorn parking", "Expenses:Clubs:Parking", "12.00"),
    usual("f000000000000015", "Hawthorn pool", "Expenses:Clubs:Pool", "18.00"),
  ];
  const examples = [
    "Quill home insurance",
    "Quill insurance 120",
    "Quill insurance",
    "Juniper Insurance Brokers 120",
    "insurance 64",
    "Juniper bank 64",
    "Thistle from Alder",
    "Thistle 64 Alder",
    "Hawthorn 30",
    "Hawthorn dues",
    "dues 30",
    "clubs 18",
    "Hawthorn pool 18 EUR",
  ];
  // A rule named only by category words is proposed for its whole name.
  const wholeGroups = { ...groups, "Expenses:Car:Fuel": {}, "Expenses:Car:Parking": {} };
  const wholeRules = [
    usual("f000000000000016", "Car insurance", "Expenses:Insurance:Car", "90.00"),
    usual("f000000000000017", "Insurance", "Expenses:Insurance:Home", "120.00"),
  ];
  compareMatchers(rules, groups, examples);
  compareMatchers(wholeRules, wholeGroups, [
    "Car insurance 90",
    "car insurance",
    "Juniper car 90",
    "Juniper Insurance Brokers 120",
  ]);
  const quiet = matchRules(rules, "Quill insurance", groups, "2026-11-02", "EUR", "en-GB");
  assert.deepEqual(
    [quiet.matches.length, quiet.suggestions.map((m) => m.matched_words)],
    [0, [["quill"]]],
  );
  assert.equal(
    matchRules(rules, "Juniper Insurance Brokers 120", groups, "2026-11-02", "EUR", "en-GB")
      .suggestions.length,
    0,
  );
  assert.equal(
    matchRules(rules, "Thistle from Alder", groups, "2026-11-02", "EUR", "en-GB").rule_id,
    null,
  );
  assert.equal(
    matchRules(wholeRules, "Car insurance 90", wholeGroups, "2026-11-02", "EUR", "en-GB").rule_id,
    "f000000000000016",
  );
  const whole = matchRules(wholeRules, "car insurance", wholeGroups, "2026-11-02", "EUR", "en-GB");
  assert.deepEqual(
    [whole.matches.map((m) => m.matched_words), whole.suggestions.length],
    [[["car", "insurance"]], 0],
  );
  assert.equal(
    matchRules(
      wholeRules,
      "Juniper Insurance Brokers 120",
      wholeGroups,
      "2026-11-02",
      "EUR",
      "en-GB",
    ).suggestions.length,
    0,
  );
});
test("calendar quantities, anchored periods, paid choices and statuses stay per rule", () => {
  assert.deepEqual(textAmounts("1 nov 2026 2026-11-01 01/11/2026 20 EUR"), [20]);
  assert.deepEqual(textAmounts("1. November 2026 1.200,50 EUR", "de-DE"), [1200.5]);
  const r = rule({
    schedule: { every: "month", interval: 3, from: "2026-02-28", "anchor-day": 31 },
  });
  assert.equal(periodFor(r, "2026-05-01"), "2026-05-31");
  assert.equal(periodFor(r, "2025-12-01"), "2025-11-30");
  assert.equal(
    paymentInPeriod(
      {
        ...r,
        payments: [{ id: "1", date: "2026-05-02", rule: { id: r.id, occurrence: "2026-05-31" } }],
      },
      "2026-05-20",
    ).id,
    "1",
  );
  assert.equal(
    paymentInPeriod({ ...r, payments: [{ id: "1", date: "2026-05-02" }] }, "2026-08-20"),
    undefined,
  );
  assert.equal(
    ruleStatus(
      rule({
        date: "2026-11-15",
        payments: [{ id: "1", date: "2026-11-02", rule: { id: r.id, occurrence: "2026-11-15" } }],
      }),
      "2026-11-02",
    ),
    "stale",
  );
  for (const [override, label] of [
    [{ date: "2026-11-03" }, "On track"],
    [{ date: "2026-11-02" }, "Due"],
    [{ date: "2026-11-01" }, "Overdue"],
    [{ last_payment: { date: "2026-11-15" } }, "Already paid"],
    [{ lifecycle: "paused" }, "Paused"],
    [{ lifecycle: "ended" }, "Ended"],
    [{ lifecycle: "removed" }, "Removed"],
  ])
    assert.equal(statusLabel(ruleStatus(rule(override), "2026-11-02")), label);
  assert.deepEqual(ruleAmounts(rule()), { EUR: 20 });
  assert.equal(complexRule(rule()), false);
  assert.equal(
    complexRule(
      rule({
        postings: [...rule().postings, { account: "Expenses:Fees", amount: "1", commodity: "EUR" }],
      }),
    ),
    true,
  );
});
test("Add patterns retain inactive rules, stored postings, aliases and paid history", async () => {
  const raw = [rule(), rule({ id: "f000000000000002", lifecycle: "paused" })];
  const entry = storeEntry({
    description: "Willow club",
    date: "2026-10-15",
    postings: raw[0].postings,
  });
  const patternsOf = async (row, audit) =>
    (await buildLedger({ defaultCurrency: "EUR", accounts, entries: [row], rules: raw, audit }))
      .patterns;
  const built = await patternsOf(entry);
  assert.deepEqual(built.payments["Assets:Purse"].aliases, ["purse"]);
  assert.equal(built.rules.length, 2);
  assert.equal(built.rules[0].last_payment.id, entry.id);
  assert.equal(built.rules[0].next_due, raw[0].date);
  assert.deepEqual(built.rules[0].postings, raw[0].postings);
  const linked = { ...entry, rule: { id: raw[0].id, occurrence: "2026-10-15" } };
  const audit = [
    { id: "a".repeat(32), kind: "draft", entry_id: linked.id },
    {
      kind: "rule",
      rule_action: "undone",
      undoes: "a".repeat(32),
      reversal_id: "0000000000000002",
      rule_changes: [],
    },
    {
      kind: "rule-review",
      rule_id: raw[0].id,
      rule_verdict: "propose-removal",
      reason: "Check it",
    },
    { kind: "rule", rule_action: "kept", rule_id: raw[0].id, rule_changes: [] },
  ];
  const undone = await patternsOf(linked, audit);
  assert.equal(undone.rules[0].last_payment, null);
  assert.deepEqual(undone.rules[0].payments, []);
  assert.equal(undone.rules[0].review, null);
  assert.equal(undone.rules[0].review_state, "owner-kept");
});
test("the browser and the forecast agree on every occurrence of a schedule", async () => {
  const root = join(sourceApplication, "fixtures/page-data/ledger");
  const rules = JSON.parse(await readFile(join(root, "data/forecast.json"), "utf8"));
  const { forecasts } = (await buildData(root, { today: "2026-11-04" })).dashboard;
  const items = forecasts.flatMap((forecast) => forecast.items);
  for (const r of rules.filter((row) => row.lifecycle === "active" && !row.bill)) {
    const { every, interval, "anchor-day": anchor } = r.schedule;
    const dates = items.filter((row) => row.description === r.description).map((row) => row.date);
    const step = interval * (every === "year" ? 12 : 1);
    const skipped = r.date < forecasts[0].start ? 1 : 0;
    assert.ok(dates.length, r.description);
    assert.deepEqual(
      dates.map((_, index) => occurrenceDate(r.date, step * (index + skipped), anchor)),
      dates,
      r.description,
    );
    for (const date of dates) assert.equal(periodFor(r, date), date);
  }
});
test("guess card renders payment choices, duplicate entry link, missing payer and read-only planned conversions", async () => {
  const server = await createTestServer();
  try {
    const data = await loadPublishedData(server);
    data.dashboard.meta.ledger.locale = "en-GB";
    data.dashboard.meta.ledger.defaultCurrency = "EUR";
    data.dashboard.meta.accounts = accounts;
    (await server.ssrLoadModule("/app/data.ts")).setData(data);
    const { RuleGuessChoice } = await server.ssrLoadModule("/app/live/rule-guess.tsx");
    const { buildSentence } = await server.ssrLoadModule("/app/live/builder.ts");
    const match = matchRules([rule()], "Willow 21 EUR", accounts, "2026-11-02", "EUR").matches[0];
    const render = (r, text = "Willow 21 EUR", date = "2026-11-02", currency = "EUR") =>
      renderToStaticMarkup(
        createElement(RuleGuessChoice, {
          rule: r,
          match,
          text,
          currency,
          initialDate: date,
          disabled: false,
          onAdd: () => {},
          onDecline: () => {},
        }),
      );
    const html = render(rule());
    assert.match(html, /Matched ‘willow’ and €21.00/);
    assert.match(html, /This payment only/);
    assert.match(html, /Update the rule too/);
    assert.match(html, /Date from .* to /);
    assert.match(render(rule(), "Willow mop 21"), /Amount from/);
    assert.match(render(rule(), "Willow 21 eUr"), /Amount from/);
    assert.doesNotMatch(render(rule(), "Willow 21 USD"), /Amount from/);
    for (const [words, date] of [
      ["Willow 20 EUR on 28 dec", "2026-12-28"],
      ["Willow 20 EUR on 28 Dec 2027", "2027-12-28"],
    ]) {
      const typed = buildSentence(
        words,
        { people: [], payments: accounts },
        {},
        false,
        "2027-01-03",
      );
      assert.match(render(rule(), words, typed.fields.date.value), new RegExp(`value="${date}"`));
    }
    const inrRule = rule({
      postings: [
        posting("Expenses:Club", "700.00", "INR"),
        posting("Assets:Purse", "-700.00", "INR"),
      ],
    });
    data.dashboard.meta.ledger.defaultCurrency = "INR";
    data.dashboard.meta.accounts = {
      ...accounts,
      "Assets:Purse": { ...accounts["Assets:Purse"], currency: "INR" },
    };
    (await server.ssrLoadModule("/app/data.ts")).setData(data);
    for (const words of [
      "Willow Energy 45 USD and INR 700",
      "Willow $700",
      "Willow $45",
      "Willow 450 usd",
      "Willow INR 720 and INR 730",
      "Willow on 28 Dec, 2026 paid INR 700",
      "Willow on Dec 28, 2026 paid INR 700",
    ]) {
      assert.doesNotMatch(render(inrRule, words, "2027-01-03", "INR"), /Amount from/, words);
    }
    for (const words of ["Willow INR 730 and 45 USD", "Willow ₹730", "Willow 730 then 45"])
      assert.match(render(inrRule, words, "2027-01-03", "INR"), /Amount from/, words);
    const usdRule = rule({
      postings: [
        posting("Expenses:Club", "700.00", "USD"),
        posting("Assets:Purse", "-700.00", "USD"),
      ],
    });
    data.dashboard.meta.ledger.locale = "en-US";
    data.dashboard.meta.ledger.defaultCurrency = "USD";
    (await server.ssrLoadModule("/app/data.ts")).setData(data);
    assert.doesNotMatch(render(usdRule, "Willow CA$45", "2027-01-03", "USD"), /Amount from/);
    assert.match(render(usdRule, "Willow $45", "2027-01-03", "USD"), /Amount from/);
    data.dashboard.meta.ledger.locale = "en-GB";
    data.dashboard.meta.accounts = accounts;
    data.dashboard.meta.ledger.defaultCurrency = "EUR";
    (await server.ssrLoadModule("/app/data.ts")).setData(data);
    const unchanged = render(rule(), "Willow 20 EUR");
    assert.doesNotMatch(unchanged, /Date from |Update the rule too/);
    assert.match(html, /Not this/);
    const paid = render(rule({ payments: [{ id: "0000000000000001", date: "2026-11-01" }] }));
    assert.match(paid, /Already added for November 2026/);
    assert.match(paid, /View entry/);
    assert.match(paid, /Add another anyway/);
    const missing = render(
      rule({
        postings: [
          rule().postings[0],
          { account: "Equity:Unassigned", amount: "-20.00", commodity: "EUR" },
        ],
      }),
    );
    assert.match(missing, /Use this account from now on/);
    assert.match(missing, /Choose an account/);
    const foreign = render(
      rule({
        postings: [
          { ...rule().postings[0], cost: { amount: "18.00", commodity: "GBP", per: "total" } },
          { account: "Assets:Purse", amount: "-18", commodity: "EUR" },
        ],
      }),
    );
    assert.match(foreign, /Planned conversion/);
    assert.match(foreign, /Statement reconciliation will correct it/);
    const { RuleSaved } = await server.ssrLoadModule("/app/live/rule-saved.tsx");
    const completed = {
      id: "0".repeat(32),
      created_at: "2026-11-02T12:00:00Z",
      result: {
        audit_id: "1".repeat(32),
        description: "Willow club",
        rule: { id: rule().id },
        next_due: "2026-12-15",
        can_undo: false,
      },
    };
    const saved = (draft) =>
      renderToStaticMarkup(createElement(RuleSaved, { draft, online: true }));
    assert.doesNotMatch(saved(completed), />Undo</);
    assert.match(saved(completed), /Next due/);
  } finally {
    await server.close();
  }
});
test("last payment links keep the first match by either ID and follow both snapshots", (t) => {
  const data = {
    dashboard: {
      transactions: [
        { id: "first/row", storeId: "alias", date: "2026-02-02" },
        { id: "alias", storeId: "first/row", date: "2026-03-01" },
        { id: "last", storeId: "alias", date: "2026-04-01" },
      ],
    },
  };
  let today = "2026-06-30";
  const h = hookHarness("../app/entry-links.ts", {
    "./data": data,
    "./date-time": { localDate: () => today },
  });
  t.after(() => h.close());
  const paid = (id) => ({ last_payment: { id } });
  let rules = [paid("alias"), paid("first/row"), {}, paid("alias"), paid("missing?")];
  const links = h.render((m) => m.useLastPaymentLinks(rules));
  assert.equal(links("alias"), "/expenses/explorer/?month=2026-02&entry=first%2Frow");
  assert.equal(links("first/row"), links("alias"));
  assert.equal(links("missing?"), "/expenses/explorer/?month=2026-06&entry=missing%3F");
  today = "2026-07-01";
  assert.equal(h.render(), links);
  assert.equal(links("missing?"), "/expenses/explorer/?month=2026-07&entry=missing%3F");

  rules = [paid("last"), paid("alias")];
  assert.equal(h.render()("last"), "/expenses/explorer/?month=2026-04&entry=last");
  data.dashboard = { transactions: data.dashboard.transactions.slice(1) };
  assert.equal(h.render()("alias"), "/expenses/explorer/?month=2026-03&entry=alias");
});

test("Rules reads transactions at most once and stops when all payments are found", (t) => {
  const reads = [];
  const transactions = new Proxy(
    ["one", "two", "three"].map((id) => ({ id, date: "2026-02-01" })),
    {
      get(rows, key) {
        if (typeof key === "string" && /^\d+$/.test(key)) reads.push(key);
        return rows[key];
      },
    },
  );
  const h = hookHarness("../app/entry-links.ts", {
    "./data": { dashboard: { transactions } },
    "./date-time": {},
  });
  t.after(() => h.close());
  const one = { last_payment: { id: "one" } };
  const two = { last_payment: { id: "two" } };
  h.render((m) => m.useLastPaymentLinks([{}]));
  assert.deepEqual(reads, []);
  const single = h.render((m) => m.useLastPaymentLinks([one]));
  assert.equal(single("one"), "/expenses/explorer/?month=2026-02&entry=one");
  assert.deepEqual(reads, ["0"]);
  reads.length = 0;
  const rules = [one, two, one];
  const links = h.render((m) => m.useLastPaymentLinks(rules));
  assert.equal(links("two"), "/expenses/explorer/?month=2026-02&entry=two");
  assert.equal(links("one"), "/expenses/explorer/?month=2026-02&entry=one");
  assert.equal(h.render(), links);
  assert.deepEqual(reads, ["0", "1"]);
});

test("Rules rows render lifecycle controls, native facts, review proposals and offline disabled controls", async () => {
  const server = await createTestServer();
  try {
    const data = await loadPublishedData(server);
    data.dashboard.meta.ledger.locale = "en-GB";
    data.dashboard.meta.accounts = accounts;
    (await server.ssrLoadModule("/app/data.ts")).setData(data);
    const { RuleRow } = await server.ssrLoadModule("/app/rules.tsx");
    const render = (r, readonly = false) =>
      renderToStaticMarkup(
        createElement(RuleRow, {
          rule: r,
          readonly,
          busy: false,
          onEdit: () => {},
          operate: async () => true,
        }),
      );
    const monthEnd = { every: "month", interval: 1, from: "2020-01-31", "anchor-day": 31 };
    const active = render(
      rule({
        date: "2999-01-01",
        rule_status: "on-track",
        last_payment: { id: "0000000000000001", date: "2026-10-15" },
      }),
    );
    assert.match(active, /€20.00/);
    assert.match(active, /Purse/);
    assert.match(active, /Monthly/);
    assert.match(active, /On track/);
    assert.match(active, />Pause</);
    assert.match(active, />End</);
    assert.match(render(rule({ lifecycle: "paused" })), />Resume</);
    assert.match(render(rule({ lifecycle: "ended" })), />Restore</);
    assert.match(render(rule({ rule_status: "stale" })), /Move past last payment/);
    assert.match(render(rule({ date: "2999-01-01", rule_status: "overdue" })), /On track/);
    const proposal = render(
      rule({
        origin: { kind: "monthly-history" },
        review: { rule_verdict: "propose-removal", reason: "Already covered" },
      }),
    );
    assert.match(proposal, /Made automatically/);
    assert.match(proposal, /Already covered/);
    assert.match(proposal, />Keep</);
    // A due date that has passed is offered first, a later one last, and never when it has
    // a payment, a bill or a rule that is not active.
    const skip = "Skip this due date",
      labels = (html) => [...html.matchAll(/<button[^>]*>([^<]*)</g)].map((match) => match[1]);
    const overdue = render(rule({ date: "2020-01-31", schedule: monthEnd }));
    assert.equal(labels(overdue)[0], skip);
    assert.match(overdue, /Not paid on 31 January\? Skip it and wait for 29 February\./);
    assert.equal(labels(active).at(-1), skip);
    assert.match(active, /Not paying on 1 January\? Skip it and wait for 1 February\./);
    const yearly = render(rule({ date: "2020-02-29", schedule: { ...monthEnd, every: "year" } }));
    assert.match(yearly, /Not paid on 29 February 2020\? Skip it and wait for 28 February 2021\./);
    for (const other of [
      { lifecycle: "paused" },
      { rule_status: "stale" },
      { bill: { amount: "20.00", occurrence: rule().date, evidence: [] } },
    ])
      assert.ok(!labels(render(rule(other))).includes(skip));
    const skipped = render(rule({ date: "2999-02-01", skipped: "2999-01-01" }));
    assert.match(skipped, /Skipped 1 January\. Next due 1 February\./);
    assert.ok(labels(skipped).includes("Undo"));
    const offline = render(rule(), true);
    const buttons = [...offline.matchAll(/<button([^>]*)>/g)];
    assert.ok(buttons.length > 0);
    assert.ok(buttons.every((b) => b[1].includes('disabled=""')));
  } finally {
    await server.close();
  }
});

test("chosen payment date owns the cadence and older payments keep the current next due", () => {
  const r = rule();
  assert.equal(nextDueForPayment(r, ""), r.date);
  assert.equal(paymentInPeriod(r, ""), undefined);
  assert.equal(nextDueForPayment(r, "2026-11-02"), "2026-12-15");
  assert.equal(nextDueForPayment(r, "2026-12-16"), "2027-01-15");
  const skips = ["2026-12-15", "2027-01-15"];
  assert.equal(nextDueForPayment({ ...r, skips }, "2026-11-02"), "2027-02-15");
  assert.equal(
    nextDueForPayment(
      {
        ...r,
        date: "2027-01-15",
        schedule: { every: "month", from: "2027-01-15" },
        payments: [{ date: "2026-12-15" }],
      },
      "2026-10-15",
    ),
    "2027-01-15",
  );
});

test("a chosen late date reanchors the next due date while preserving the interval", () => {
  const r = rule({ schedule: { ...rule().schedule, interval: 3 } });
  assert.equal(changedPaymentDay(r, "2026-11-10"), "");
  assert.equal(changedPaymentDay(r, "2026-11-18"), "");
  assert.equal(changedPaymentDay(r, "2026-11-25"), "2026-11-15");
  assert.equal(nextDueForPayment(r, "2026-11-25", true), "2027-02-25");
});

test("an early usual payment preview uses the nearby due date, even across months", () => {
  const due = "2026-11-02",
    previous = "2026-10-02",
    r = rule({
      date: due,
      schedule: { every: "month", from: due },
      payments: [{ id: "1", date: previous, rule: { id: rule().id, occurrence: previous } }],
    });
  assert.equal(periodFor(r, "2026-10-27"), due);
  assert.equal(paymentInPeriod(r, "2026-10-27"), undefined);
  assert.equal(nextDueForPayment(r, "2026-10-27"), "2026-12-02");
  assert.equal(
    paymentInPeriod(
      {
        ...r,
        date: "2026-12-02",
        schedule: { ...r.schedule, from: "2026-12-02" },
        payments: [{ id: "2", date: "2026-10-27" }],
      },
      "2026-11-01",
    ).id,
    "2",
  );
  assert.equal(nextDueForPayment(r, "2026-10-05"), due);
});

test("an early fixed amount change offers a new day and previews it from the payment", () => {
  for (const [due, day, interval, next, reanchored] of [
    ["2026-12-20", "2026-12-10", 1, "2027-01-20", "2027-01-10"],
    ["2027-01-05", "2026-12-27", 1, "2027-02-05", "2027-01-27"],
    ["2026-02-05", "2026-01-31", 1, "2026-03-05", "2026-02-28"],
    ["2026-10-05", "2026-09-30", 3, "2027-01-05", "2026-12-30"],
  ]) {
    const r = rule({ date: due, schedule: { every: "month", interval, from: due } });
    assert.equal(changedPaymentDay(r, day), "");
    assert.equal(changedPaymentDay(r, day, true), due);
    assert.equal(nextDueForPayment(r, day), next);
    assert.equal(nextDueForPayment(r, day, true), reanchored);
  }
});

test("the early date offer respects the due occurrence, grace period and rule type", () => {
  const r = rule();
  assert.equal(changedPaymentDay(r, "2026-10-10", true), "");
  assert.equal(changedPaymentDay(r, "2026-11-12", true), "");
  assert.equal(changedPaymentDay({ ...r, amount: "varies" }, "2026-11-05", true), "");
  assert.equal(changedPaymentDay({ ...r, bill: { occurrence: r.date } }, "2026-11-05", true), "");
  const weekly = { ...r, schedule: { ...r.schedule, every: "week" } };
  assert.equal(changedPaymentDay(weekly, "2026-11-05", true), "");
  const quarterly = { ...r, schedule: { ...r.schedule, interval: 3 } };
  assert.equal(changedPaymentDay(quarterly, "2026-10-15", true), "");
});

test("compact rule with 3 latest payments still matches older periods via paid_periods", () => {
  const r = rule({
    date: "2026-11-15",
    schedule: { every: "month", from: "2026-07-15" },
    payments: [
      { id: "p3", date: "2026-10-15", rule: { id: rule().id, occurrence: "2026-10-15" } },
      { id: "p2", date: "2026-09-15", rule: { id: rule().id, occurrence: "2026-09-15" } },
      { id: "p1", date: "2026-08-15", rule: { id: rule().id, occurrence: "2026-08-15" } },
    ],
    paid_periods: ["2026-07-15", "2026-08-15", "2026-09-15", "2026-10-15"],
  });
  // Latest 3 match directly with full payment record including id
  assert.equal(paymentInPeriod(r, "2026-10-14")?.id, "p3");
  // 4th oldest period (truncated from payments) still matches via paid_periods
  assert.deepEqual(paymentInPeriod(r, "2026-07-12"), {
    date: "2026-07-15",
    rule: { id: r.id, occurrence: "2026-07-15" },
  });
  // Unpaid period returns undefined
  assert.equal(paymentInPeriod(r, "2026-06-15"), undefined);
});
