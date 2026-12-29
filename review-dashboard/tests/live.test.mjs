import { bank, card, wallet, metadata } from "./metadata-fixture.mjs";
import "./test-isolation.mjs";
import assert from "node:assert/strict";
import { test } from "node:test";
import { moneySettings, setMoneySettings } from "../scripts/formatting.mjs";
import { createTestServer as createServer } from "./test-isolation.mjs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { buildLedger } from "./build-data.mjs";
import * as store from "./store-fixtures.mjs";
import { buildSentence, draftPieces, PATTERN_DEFS, payLabel } from "../app/live/builder.ts";
const PAYS = { savings: bank, card, cash: "Pocket", wallet };
const data = {
  extensions: { fuel: { ask: true } },
  patterns: {
    fuel: {
      count: 19,
      usualPay: PAYS.savings,
      usualShare: 15,
      usualExpense: "Expenses:Transport:Fuel",
      last: [],
    },
  },
  people: ["Casey"],
  accounts: Object.keys(metadata),
  payments: metadata,
};
let sequence = 0;
/** A payment of `amount` from `pay`; an id starting with "f" makes it a recurring rule. */
const payment = (date, description, account, amount, pay = bank, more = {}) =>
  (more.id?.startsWith("f") ? store.rule : store.entry)({
    id: (++sequence).toString(16).padStart(16, "0"),
    date,
    description,
    postings: [store.posting(account, amount.toFixed(2)), store.posting(pay, (-amount).toFixed(2))],
    ...more,
  });
/** What the composer suggests from these documents. */
const patternsOf = async ({ accounts = metadata, fuel = false, ...documents }) =>
  (
    await buildLedger({
      ...documents,
      accounts,
      ...(fuel ? { extensions: { fuel: { ask: true } } } : {}),
      entries: (documents.entries ?? []).map((row) =>
        Object.assign(row, { extensions: fuel ? { fuel: null } : {} }),
      ),
    })
  ).patterns;
const build = (text, edits = {}, files = false) =>
  buildSentence(text, data, edits, files, "2026-10-30");
test("Add treats a typed points count as units and accepts an explicit money value", () => {
  assert.equal(build("Earned 500 Fern Rewards points").fields.amount.value, "");
  const redeemed = build("Redeemed 500 Fern Rewards points for lunch worth 125 USD").fields;
  assert.equal(redeemed.amount.value, "125");
  assert.equal(redeemed.currency.value, "USD");
});
test("prototype examples identify all seven familiar patterns and something new", () => {
  for (const [text, pattern] of [
    ["petrol 875.25 8.5l 190km", "fuel"],
    ["cab 96 to office", "ride"],
    ["paper lantern renewed $5", "sub"],
    ["casey paid back 430 coffee", "payback"],
    ["bike chain lube 450 fablemart card", "new"],
    ["dinner 600 moss", "dining"],
    ["card bill 2300", "cardbill"],
    ["cashback 798", "rewards"],
  ])
    assert.equal(build(text).pattern, pattern, text);
  assert.equal(PATTERN_DEFS.length, 7);
});
test("fuel quantities, history, edits and source provenance survive structured serialization", () => {
  const b = build("petrol 875.25 8.5l 190km");
  assert.equal(b.fields.amount.value, "875.25");
  assert.equal(b.fields.litres.value, "8.5");
  assert.equal(b.fields.km.value, "190");
  assert.equal(b.fields.pay.source, "missing");
  assert.equal(b.fields.pay.value, "");
  assert.equal(b.fields.outlet.source, "missing");
  assert.equal(build("petrol", {}, true).fields.outlet.source, "agent");
  assert.equal(b.fields.date.value, "2026-10-30");
  const edited = build("petrol 875.25 8.5l 190km", { outlet: "Fable Fuels", pay: PAYS.cash });
  assert.equal(edited.fields.outlet.source, "typed");
  assert.equal(edited.fields.pay.source, "typed");
  assert.equal(draftPieces(edited).fields.outlet.value, "Fable Fuels");
  assert.ok(!("shown" in draftPieces(edited).fields.outlet));
  for (const key of Object.keys(b.fields))
    assert.equal(build("petrol", { [key]: "manual" }).fields[key].source, "typed", key);
  assert.equal(build("petrol", { outlet: "" }, true).fields.outlet.source, "agent");
});
test("Add shows the inherited display category while retaining the suggested posting account", async () => {
  const account = "Expenses:Market:Dining:Corner Store";
  const accounts = {
    ...metadata,
    "Expenses:Market": { category: "Groceries" },
    "Expenses:Market:Dining": { category: "Meals" },
    [account]: {},
  };
  const patterns = await patternsOf({
    accounts,
    entries: [payment("2026-01-02", "Corner Store meal", account, 20)],
  });
  const built = buildSentence("Corner Store dinner 20", patterns, {}, false, "2026-01-02");
  assert.equal(patterns.patterns.dining.usualCategory, "Meals");
  assert.equal(built.fields.category.shown, "Meals");
  assert.equal(built.fields.category.value, account);
  assert.equal(draftPieces(built).fields.category.value, account);
  assert.equal(
    buildSentence("Corner Store dinner 20", patterns, { category: "manual" }, false, "2026-01-02")
      .fields.category.shown,
    "manual",
  );
});
test("dates, payment hints, merchant text and word boundaries handle edge cases", () => {
  for (const text of ["petrol ₹875.25 8.5 litres 251 km", "petrol rs. 875.25 8.5ltr 190km"])
    assert.equal(build(text).fields.amount.value, "875.25");
  assert.equal(build("petrol 27/10/2026 200").fields.date.value, "2026-10-27");
  assert.equal(build("petrol 200 yesterday").fields.date.value, "2026-10-29");
  assert.equal(build("petrol 200 today").fields.date.value, "2026-10-30");
  assert.equal(build("petrol 2026-09-03 200").fields.amount.value, "200");
  assert.equal(build("petrol 5 November 200").fields.date.value, "2026-11-05");
  assert.equal(build("petrol 2026-02-30 200").fields.date.value, "2026-10-30");
  for (const [hint, pay] of [
    ["card", PAYS.card],
    ["checking", bank],
    ["wallet", wallet],
    ["Lunch balance", wallet],
    ["Travel card", card],
    ["cash", PAYS.cash],
  ]) {
    const sentence = build(`petrol 300 ${hint}`);
    assert.equal(sentence.pattern, "fuel", hint);
    assert.equal(sentence.fields.pay.value, pay, hint);
  }
  assert.equal(build("chocolate 40").pattern, "new");
  assert.equal(build("fuel 100 at Fable Fuels").fields.outlet.value, "Fable Fuels");
  assert.equal(build("cab 96 to office").fields.route.value, "to office");
  assert.equal(build("cab 96 to office").fields.service.value, "cab");
  // An upload's unread pieces say what each one is, and "with receipt" is never a description (B-2 P3).
  const filesOnly = Object.values(build("", {}, true).fields)
    .filter((f) => f.source === "agent" && f.shown.endsWith("from your upload"))
    .map((f) => f.shown);
  assert.ok(filesOnly.length > 1);
  assert.equal(new Set(filesOnly).size, filesOnly.length, filesOnly.join(" | "));
  assert.equal(
    build("Copper Finch Café 18.60 with receipt", {}, true).fields.what.value,
    "Copper Finch Café",
  );
  assert.notEqual(build("Lunch 18.60 with receipt", {}, true).fields.what?.value, "receipt");
  // A ride's service keeps the typed name and case (B-2 P10).
  assert.equal(build("Cedar Taxi, paid with my card").fields.service.value, "Cedar Taxi");
  assert.equal(build("Taxi 120 to the station").fields.service.value, "Taxi");
  assert.equal(build("taxi Cedar 80").fields.service.value, "taxi Cedar");
  assert.equal(build("Liora paid me back 430 coffee").fields.person.value, "liora");
  assert.equal(build("paper lantern renewed $5").fields.currency.value, "USD");
  assert.equal(build("lube ₹450 Fablemart card").fields.what.value, "lube Fablemart");
  // Taken pieces leave no separators behind, and typed words keep their case.
  assert.equal(build("Copper Finch Café, ₹18.60, cash").fields.what.value, "Copper Finch Café");
  assert.equal(build("Juniper Table, 46.80, cash, today").fields.what.value, "Juniper Table");
  assert.doesNotMatch(
    build(`Sent 1000 from ${bank} to ${wallet}`).fields.what.value,
    /:/,
    "Typed account paths are payment pieces, not description debris",
  );
});
test("pattern statistics count the ledger's entries and keep the last three", async () => {
  const account = "Expenses:Transport:Fuel";
  const accounts = { ...metadata, [account]: {} };
  const b = await patternsOf({
    fuel: true,
    accounts,
    entries: [
      payment("2026-01-02", "Petrol", account, 20),
      payment("2026-01-03", "Petrol", account, 25),
      payment("2026-01-04", "Petrol", account, 30),
      payment("2026-01-05", "Petrol", account, 35, "Pocket"),
    ],
  });
  assert.equal(b.patterns.fuel.count, 4);
  assert.equal(b.patterns.fuel.usualPay, bank);
  assert.equal(b.patterns.fuel.usualShare, 3);
  assert.deepEqual(
    b.patterns.fuel.last.map((x) => x.amount),
    ["35", "30", "25"],
  );
  assert.equal(b.patterns.fuel.usualExpense, account);
  assert.deepEqual(await patternsOf({ accounts: {} }), {
    patterns: {},
    people: [],
    accounts: [],
    payments: {},
    merchants: {},
    rules: [],
  });
});
test("API URLs, action errors, timeouts and atomic concurrent data reload", async () => {
  const server = await createServer({
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, ws: false },
    appType: "custom",
  });
  const original = globalThis.fetch;
  try {
    const { api, apiUrl, request, errorMessage, conditionalList } =
      await server.ssrLoadModule("/app/live/api.ts");
    assert.equal(apiUrl("drafts", "/"), "/api/drafts");
    assert.equal(apiUrl("/health", "/expenses/"), "/expenses/api/health");
    assert.equal(apiUrl("health", "/expenses"), "/expenses/api/health");
    assert.equal(errorMessage(413, { detail: "Too large" }), "Too large");
    assert.match(errorMessage(500, null), /HTTP 500/);
    globalThis.fetch = async (url, init) => {
      assert.equal(
        Object.keys(init.headers || {}).some((x) => /tailscale|identity/i.test(x)),
        false,
      );
      return new Response(JSON.stringify({ detail: "Cannot discard a working draft" }), {
        status: 409,
      });
    };
    await assert.rejects(
      request("drafts"),
      (e) => e.status === 409 && /Cannot discard/.test(e.message),
    );
    globalThis.fetch = async () => new Response("not JSON", { status: 502 });
    await assert.rejects(request("health"), /HTTP 502/);
    globalThis.fetch = async () => {
      throw new TypeError("offline");
    };
    await assert.rejects(request("health"), /Could not reach/);
    const list = conditionalList("statements");
    globalThis.fetch = async () =>
      Response.json({ sessions: [] }, { headers: { ETag: 'W/"one"' } });
    const firstList = await list();
    let releaseList;
    globalThis.fetch = async (_url, init) => {
      assert.equal(init.headers["If-None-Match"], 'W/"one"');
      return new Promise((resolve) => {
        releaseList = resolve;
      });
    };
    const heldList = list();
    const oldList = releaseList;
    const newList = list();
    releaseList(Response.json({ sessions: [{ id: "willow" }] }, { headers: { ETag: 'W/"two"' } }));
    const currentList = await newList;
    oldList(new Response(null, { status: 304 }));
    assert.equal(await heldList, currentList, "A delayed 304 cannot replace a newer list");
    globalThis.fetch = async () => Response.json({ sessions: [], fresh: false });
    assert.deepEqual(await list(), { ...currentList, fresh: false });
    globalThis.fetch = async (_url, init) => {
      assert.equal(init.headers["If-None-Match"], 'W/"two"');
      return new Response(null, { status: 304 });
    };
    assert.equal(await list(), currentList, "304 reuses the parsed object");
    assert.notEqual(currentList, firstList);
    globalThis.fetch = async () =>
      Response.json({ drafts: [], review: { revision: "before", items: [{ id: "settled" }] } });
    await api.queue();
    const contended = {
      drafts: [{ id: "willow", state: "added" }],
      review: { revision: "current", items: [] },
      fresh: false,
    };
    globalThis.fetch = async () => Response.json(contended);
    assert.deepEqual(await api.queue(), contended);
    globalThis.fetch = async (_url, init) =>
      new Promise((_, reject) =>
        init.signal.addEventListener("abort", () =>
          reject(new DOMException("aborted", "AbortError")),
        ),
      );
    await assert.rejects(request("health", {}, 1), /took too long/);
    let finishRead, readSignal;
    globalThis.fetch = async (_url, init) => {
      assert.equal(init.keepalive, true);
      readSignal = init.signal;
      return new Promise((resolve) => {
        finishRead = () => resolve(new Response("{}"));
      });
    };
    const cancel = new AbortController();
    const pending = request("health", { signal: cancel.signal });
    cancel.abort();
    await assert.rejects(pending, (e) => e.name === "AbortError");
    assert.equal(
      readSignal.aborted,
      false,
      "Read cancellation must not abort WebKit transport during departure",
    );
    finishRead();
    await new Promise((resolve) => setImmediate(resolve));
    let writeSignal;
    globalThis.fetch = async (_url, init) =>
      new Promise((_, reject) => {
        assert.equal(init.keepalive, true);
        writeSignal = init.signal;
        init.signal.addEventListener("abort", () =>
          reject(new DOMException("aborted", "AbortError")),
        );
      });
    const stopWrite = new AbortController();
    const writing = request("drafts", { method: "POST", body: "{}", signal: stopWrite.signal });
    stopWrite.abort();
    await assert.rejects(writing, (e) => e.name === "AbortError");
    assert.equal(writeSignal.aborted, true, "Writes retain transport cancellation");
    const m = await server.ssrLoadModule("/app/data.ts");
    let notified = 0;
    const off = m.subscribeData(() => notified++);
    let calls = 0;
    const fetchedUrls = [];
    globalThis.fetch = async (url, init) => {
      calls++;
      fetchedUrls.push(String(url));
      assert.equal(init.cache, "no-store");
      return new Response(
        JSON.stringify({
          tag: "new",
          url,
          meta: { ledger: { extensions: { fuel: { ask: true } } } },
        }),
      );
    };
    const a = m.reloadData(),
      b = m.reloadData(),
      c = m.reloadData();
    assert.notEqual(a, b, "A reload asked for during a read gets a read that starts after it");
    assert.equal(b, c, "Callers during one read share one follow-up");
    await Promise.all([a, b]);
    assert.equal(
      calls,
      4,
      "Two status reads and two dashboard reads: the first read and one shared follow-up",
    );
    assert.equal(
      fetchedUrls.some((url) => url.includes("pending-transactions") || url.includes("fuel-log")),
      false,
      "reloadData fetches only dashboard eagerly (no pending-transactions or fuel-log)",
    );
    assert.equal(notified, 2);
    const prior = m.dashboard;
    globalThis.fetch = async () => new Response("error", { status: 500 });
    await assert.rejects(m.reloadData(), /HTTP 500/);
    assert.equal(m.dashboard, prior);
    assert.equal(notified, 2, "A failed read publishes nothing");

    // Generation-addressed data fetches allow immutable HTTP caching; unversioned fallback keeps no-store.
    const seen = [];
    const generation = "a".repeat(32);
    globalThis.fetch = async (url, init) => {
      seen.push({ url, cache: init?.cache });
      if (String(url).endsWith("api/data-status")) {
        return Response.json({
          version: 1,
          epoch: "cache-test",
          generation,
          data_stale: false,
          updating: false,
        });
      }
      return new Response(
        JSON.stringify({
          tag: "immutable",
          url,
          meta: { ledger: { extensions: {} } },
        }),
      );
    };
    await m.reloadData();
    const statusFetch = seen.find((item) => String(item.url).endsWith("api/data-status"));
    const immutableFetches = seen.filter((item) =>
      String(item.url).includes(`/api/data/${generation}/`),
    );
    assert.equal(statusFetch?.cache, "no-store", "api/data-status always bypasses browser cache");
    assert.equal(immutableFetches.length, 1, "only dashboard loads eagerly from generation URL");
    assert.match(String(immutableFetches[0].url), /\/dashboard\.json\.gz$/);
    for (const item of immutableFetches) {
      assert.equal(
        item.cache,
        undefined,
        "Generation-addressed data fetches omit cache: no-store so HTTP immutable caching applies",
      );
    }
    seen.length = 0;
    await m.fetchGzipJson("dashboard", null);
    assert.equal(seen.length, 1);
    assert.match(String(seen[0].url), /\/data\/dashboard\.json\.gz$/);
    assert.equal(
      seen[0].cache,
      "no-store",
      "Unversioned static /data/*.json.gz fallback retains cache: no-store",
    );
    off();
  } finally {
    globalThis.fetch = original;
    await server.close();
  }
});
test("each draft state renders its content and permitted actions", async () => {
  const server = await createServer({
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, ws: false },
    appType: "custom",
  });
  try {
    (await server.ssrLoadModule("/app/data.ts")).setData({
      dashboard: { transactions: [{ id: "abc", month: "2026-09" }] },
      review: {},
      fuel: {},
    });
    const { DraftDetail, draftStatus } = await server.ssrLoadModule("/app/live/drafts.tsx");
    const { needsAttention, pollDelay, newestFirst } =
      await server.ssrLoadModule("/app/live/use-drafts.ts");
    const base = {
      id: "a",
      state: "working",
      text: "petrol 100",
      created_at: "2026-10-30T10:00:00Z",
      queued_at: "2026-10-30T10:00:00Z",
      files: [],
      runs: [{ start: "2026-10-30T10:00:00Z", doubts: ["No reference supplied"] }],
      questions: [],
      result: null,
    };
    const render = (d) =>
      renderToStaticMarkup(
        createElement(DraftDetail, { draft: { ...base, ...d }, onAction: async () => {} }),
      );
    const info = {
      entry_id: "e".repeat(16),
      version: "v",
      before: { description: "Fictional entry", postings: [] },
      sources: [],
    };
    const timedOut = render({
      state: "failed",
      correction: info,
      ledger_fix: { state: "failed", title: "Fictional fix", message: "Timed out" },
    });
    assert.match(timedOut, />Retry<\/button>/, "Timed-out fixes can retry from their summary");
    assert.match(timedOut, /Ledger check proposal/);
    assert.doesNotMatch(timedOut, /Unsaved entry changes/);
    const proposal = render({
      state: "question",
      correction: info,
      ledger_fix: { state: "ready", title: "Fictional fix" },
    });
    assert.equal((proposal.match(/>Discard proposal<\/button>/g) || []).length, 1);
    assert.equal((proposal.match(/>Continue editing<\/button>/g) || []).length, 1);
    assert.doesNotMatch(proposal, />Edit entry<\/button>|>Discard<\/button>/);

    assert.match(render({}), /The agent is reading it/);
    assert.doesNotMatch(render({}), /Discard/);
    assert.match(render({ state: "queued" }), /In the queue/);
    assert.match(render({ waiting: "Waiting for a clean ledger" }), /Waiting for a clean ledger/);
    assert.match(
      render({ state: "question", questions: [{ question: "Which bank?", answer: null }] }),
      /Which bank\?/,
    );
    assert.match(render({ state: "question" }), /Send answer/);
    assert.match(
      render({
        state: "question",
        questions: [{ question: "Which account did you pay from?", answer: null }],
      }),
      /<select/,
    );
    const consent = render({
      state: "question",
      account_question: {
        proposal_hash: "a".repeat(64),
        accounts: ["Shared:Accounts Receivable:Finch"],
        postings: [
          {
            account: "Shared:Accounts Receivable:Finch",
            amount: "46.80",
            commodity: "EUR",
            cost: { amount: "51.48", commodity: "USD" },
          },
        ],
      },
    });
    assert.match(consent, /total cost/);
    assert.match(consent, /51.48/);
    const categoryQuestion = render({
      state: "question",
      questions: [
        { question: "Which expense account should I use for this payment?", answer: null },
      ],
    });
    assert.match(categoryQuestion, /<textarea/);
    assert.doesNotMatch(categoryQuestion, /<select/);
    assert.match(render({ state: "failed", error: "Upload unreadable" }), /Upload unreadable/);
    assert.match(render({ state: "failed" }), /Retry/);
    assert.match(render({ state: "failed" }), /Discard/);
    const legacyFix = render({
      state: "question",
      ledger_fix: { state: "resolved", entry_id: "abc", title: "Fictional check", summary: "" },
    });
    assert.match(legacyFix, /Open current entry/);
    assert.match(legacyFix, /kept edit details are no longer available/);
    assert.doesNotMatch(legacyFix, /Finish it yourself|>Edit entry<|>Save and add</);
    assert.equal(needsAttention({ ...base, state: "failed" }), true);
    assert.equal(needsAttention({ ...base, state: "question" }), true);
    assert.equal(needsAttention(base), false);
    assert.equal(pollDelay([base]), 3000);
    assert.equal(pollDelay([]), 30000);
    assert.equal(pollDelay([{ ...base, state: "added", result: { audit_id: "receipt" } }]), 30000);
    assert.equal(
      pollDelay([
        {
          ...base,
          state: "added",
          result: { audit_id: "receipt", can_undo: false, undo_until: null },
        },
      ]),
      30000,
    );
    const input = [
      { ...base, id: "old", created_at: "2026-01-01" },
      { ...base, id: "new", created_at: "2026-10-30" },
    ];
    assert.equal(newestFirst(input)[0].id, "new");
    assert.equal(input[0].id, "old");
  } finally {
    await server.close();
  }
});

test("Queue currency questions show the accounts they name: From and To for a transfer, the card for a conversion (B-2 D9, P9)", async () => {
  const server = await createServer({
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false, ws: false },
    appType: "custom",
  });
  try {
    const accounts = {
      "Assets:Bank:Alder Checking": { kind: "bank", currency: "USD", label: "Alder Checking" },
      "Assets:Bank:Willow Travel": { kind: "bank", currency: "EUR", label: "Willow Travel" },
      "Liabilities:Cards:Lumen Card": { kind: "card", currency: "USD", label: "Lumen Card" },
    };
    (await server.ssrLoadModule("/app/data.ts")).setData({
      dashboard: {
        transactions: [],
        meta: { accounts, ledger: { defaultCurrency: "USD", locale: "en-US" } },
      },
      review: {},
      fuel: {},
    });
    const { DraftDetail, currencyPieces } = await server.ssrLoadModule("/app/live/drafts.tsx");
    const base = {
      id: "a",
      state: "question",
      created_at: "2026-11-05T10:00:00Z",
      files: [],
      runs: [],
      result: null,
    };
    const transfer = {
      ...base,
      text: "Sent 1000 from Alder Checking to Willow Travel",
      questions: [{ question: "How much arrived in EUR?", answer: null }],
      pieces: {
        fields: {
          what: { value: "Sent", source: "typed" },
          amount: { value: "1000", source: "typed" },
          pay: { value: "", source: "missing" },
          date: { value: "2026-11-05", source: "usual" },
          category: { value: "", source: "agent" },
        },
      },
      currency_request: {
        kind: "transfer",
        amount: "1000",
        sourceCurrency: "USD",
        currency: "EUR",
        sourceAccount: "Assets:Bank:Alder Checking",
        account: "Assets:Bank:Willow Travel",
        sourceLabel: "Alder Checking",
        accountLabel: "Willow Travel",
      },
    };
    const pieces = currencyPieces(transfer, transfer.pieces.fields);
    assert.deepEqual(Object.keys(pieces), ["from", "to", "amount", "date"]);
    assert.equal(pieces.from.value, "Assets:Bank:Alder Checking");
    assert.equal(pieces.to.source, "typed");
    const html = renderToStaticMarkup(
      createElement(DraftDetail, { draft: transfer, onAction: async () => {} }),
    );
    assert.match(html, /From · You typed it<\/small>Alder Checking/);
    assert.match(html, /To · You typed it<\/small>Willow Travel/);
    assert.doesNotMatch(html, /Missing|Paid with|Category/);
    const conversion = {
      ...base,
      text: "Dinner at Juniper Table, 46.80 EUR, on my card",
      questions: [{ question: "How much was charged in USD?", answer: null }],
      pieces: {
        fields: {
          amount: { value: "46.80", source: "typed" },
          currency: { value: "EUR", source: "typed" },
          place: { value: "Juniper Table", source: "typed" },
          pay: { value: "", source: "missing" },
          date: { value: "2026-11-05", source: "usual" },
        },
      },
      currency_request: {
        kind: "expense",
        amount: "46.80",
        sourceCurrency: "EUR",
        currency: "USD",
        sourceAccount: "",
        account: "Liabilities:Cards:Lumen Card",
        sourceLabel: "",
        accountLabel: "Lumen Card",
      },
    };
    const paid = renderToStaticMarkup(
      createElement(DraftDetail, { draft: conversion, onAction: async () => {} }),
    );
    assert.match(paid, /Paid with · From the question<\/small>Lumen Card/);
    assert.doesNotMatch(paid, />Missing</);
    // A payer the words already settled is kept as typed.
    const typed = {
      ...conversion,
      pieces: {
        fields: {
          ...conversion.pieces.fields,
          pay: { value: "Liabilities:Cards:Lumen Card", source: "typed" },
        },
      },
    };
    assert.equal(currencyPieces(typed, typed.pieces.fields).pay.source, "typed");
  } finally {
    await server.close();
  }
});

test("metadata labels, history names and ambiguity determine composer suggestions", async () => {
  assert.equal(payLabel(bank, metadata), "Day account");
  assert.equal(build("cashback 100 Travel card").pattern, "rewards");
  assert.equal(build("lube 100 Travel card").pattern, "new");
  const payments = {
    ...metadata,
    "Other:Plastic": { kind: "card", label: "Second card", aliases: ["card"] },
    "Other:Bank": { kind: "bank", label: "Second bank" },
  };
  for (const text of ["petrol 100 card", "petrol 100 bank transfer"]) {
    const result = buildSentence(text, { ...data, payments });
    assert.equal(result.fields.pay.value, "");
    assert.equal(result.fields.pay.source, "missing");
  }
  assert.equal(buildSentence("purchase 100 travel", { ...data, payments }).fields.pay.value, card);
  assert.equal(build("fuel 100").fields.vehicle.source, "missing");
  assert.equal(build("Casey paid me back 100").fields.person.value, "Casey");
  const shared = {
    ...data,
    payments: {
      ...metadata,
      "Other:Checking": { kind: "bank", label: "Other", aliases: ["checking"] },
    },
  };
  assert.equal(buildSentence("fuel 100 checking", shared).fields.pay.value, "");
  assert.equal(
    buildSentence("purchase 100 日常", {
      ...data,
      payments: { [bank]: { kind: "bank", label: "日常" } },
    }).fields.pay.value,
    bank,
  );
  const history = await patternsOf({
    fuel: true,
    accounts: { ...metadata, "Expenses:Fuel": {}, "Income:Cashback": {} },
    entries: [
      payment("2026-01-01", "Fern Station", "Expenses:Fuel", 100),
      payment("2026-01-02", "Rewards", card, 10, "Income:Cashback"),
    ],
  });
  const result = buildSentence("Fern Station 100", {
    ...history,
    extensions: { fuel: { ask: true } },
  });
  assert.equal(result.pattern, "fuel");
  assert.equal(result.fields.outlet.value, "Fern Station");
  assert.equal(history.patterns.rewards.count, 1);
});

test("merchant defaults use latest actual entry, forecast fallback and no pattern-wide account", async () => {
  const expense = "Expenses:Subscriptions:Paper Lantern",
    other = "Expenses:Subscriptions:Cloud Nest";
  const fuelAccount = "Expenses:Transport:Fuel";
  const accounts = { ...metadata, [expense]: {}, [other]: {}, [fuelAccount]: {} };
  const built = await patternsOf({
    accounts,
    entries: [
      payment("2026-01-01", "Paper Lantern", expense, 10),
      payment("2026-05-01", "Paper Lantern", expense, 12, card),
    ],
    rules: [
      payment("2027-01-01", "Paper Lantern", expense, 99, bank, { id: "f000000000000001" }),
      payment("2026-06-01", "Cloud Nest", other, 8, bank, { id: "f000000000000002" }),
    ].map((rule) => Object.assign(rule, { schedule: { ...rule.schedule, from: rule.date } })),
  });
  const latest = buildSentence("Paper Lantern renewed", built, {}, false, "2026-11-02");
  assert.equal(latest.fields.pay.value, card);
  assert.equal(latest.fields.amount.value, "12");
  assert.equal(latest.fields.currency.value, metadata[card].currency);
  assert.equal(latest.fields.category.value, expense);
  const fallback = buildSentence("Cloud Nest subscription", built, {}, false, "2026-11-02");
  assert.equal(fallback.fields.pay.value, bank);
  assert.equal(fallback.fields.amount.value, "8");
  assert.equal(fallback.fields.category.value, other);
  const unknown = buildSentence("Unknown Workshop subscription", built, {}, false, "2026-11-02");
  assert.equal(unknown.fields.pay.value, "");
  assert.equal(unknown.fields.category.value, "");
  const fuel = await patternsOf({
    fuel: true,
    accounts,
    entries: [payment("2026-01-01", "Fable Fuels", fuelAccount, 20)],
  });
  const unknownFuel = buildSentence(
    "Fuel at Unknown Workshop",
    { ...fuel, extensions: { fuel: { ask: true } } },
    {},
    false,
    "2026-11-02",
  );
  assert.equal(unknownFuel.fields.pay.value, "");
  assert.equal(unknownFuel.fields.category.value, "");
  assert.equal(
    buildSentence(
      "Fable Fuels",
      { ...fuel, extensions: { fuel: { ask: true } } },
      {},
      false,
      "2026-11-02",
    ).fields.pay.value,
    bank,
  );
  for (const phrase of ["payment from", "repayment", "paid me", "my share"])
    assert.equal(
      buildSentence(`${phrase} Casey coffee 20`, built, {}, false, "2026-11-02").pattern,
      "payback",
    );
});

test("one combined debit appears once in each rule history while its link is current", async () => {
  const occurrence = "2026-10-15";
  const [club, lessons] = ["f000000000000001", "f000000000000002"];
  const entry = payment(occurrence, "Willow membership and lessons", "Expenses:Food", 140, bank, {
    rule: { id: club, occurrence },
  });
  const rules = [club, lessons].map((id) =>
    store.rule({ id, description: id, date: "2026-11-15", postings: entry.postings }),
  );
  const combined = {
    kind: "change",
    note: "Combined recurring payment",
    entries: [{ id: entry.id, changed_fields: { rule: { before: null, after: entry.rule } } }],
    rules: rules.map(({ id, date }) => ({
      id,
      changed_fields: { date: { before: occurrence, after: date } },
    })),
  };
  const history = async (...audit) =>
    (
      await patternsOf({
        accounts: { ...metadata, "Expenses:Food": {} },
        entries: [entry],
        rules,
        audit,
      })
    ).rules;
  for (const rule of await history(combined)) {
    assert.deepEqual(rule.payments, [
      { id: entry.id, date: occurrence, rule: { id: rule.id, occurrence } },
    ]);
  }
  const detached = {
    kind: "change",
    entries: [{ id: entry.id, changed_fields: { rule: { before: entry.rule, after: null } } }],
  };
  const [, after] = await history(combined, detached);
  assert.ok(!after.payments.some((p) => p.rule?.id === lessons));
});

test("Add infers a recent year for a day and month while preserving an explicit year", () => {
  for (const [text, today, expected] of [
    ["dinner 45 on 28 dec", "2027-01-03", "2026-12-28"],
    ["dinner 45 on 28 Dec 2027", "2027-01-03", "2027-12-28"],
    ["dinner 45 on 8 Jan", "2026-12-29", "2026-01-08"],
    ["dinner 45 on 28 JAN", "2027-01-03", "2027-01-28"],
    ["dinner 45 on 29 Feb", "2025-01-01", "2024-02-29"],
  ]) {
    const { date, amount } = buildSentence(text, data, {}, false, today).fields;
    assert.equal(date.value, expected, text);
    assert.equal(date.source, "typed");
    assert.equal(amount.value, "45");
  }
});

test("Add keeps ordinary words beside amounts and recognises typed currency codes", () => {
  for (const [text, description, amount] of [
    ["hair gel 45", "hair gel", "45"],
    ["mop 300", "mop", "300"],
    ["book cup 120", "book cup", "120"],
    ["45 try", "try", "45"],
  ]) {
    const fields = build(text).fields;
    assert.equal(fields.what.value, description, text);
    assert.equal(fields.amount.value, amount);
    assert.equal(fields.currency.source, "usual");
  }
  for (const [text, currency] of [
    ["hair gel 45 USD", "USD"],
    ["hair gel 45 GEL", "GEL"],
    ["hair gel 45 usd", "USD"],
    ["hair gel 45 inr", "INR"],
    ["hair gel InR 45", "INR"],
  ]) {
    const fields = build(text).fields;
    assert.equal(fields.what.value, "hair gel", text);
    assert.equal(fields.amount.value, "45");
    assert.equal(fields.currency.value, currency);
    assert.equal(fields.currency.source, "typed");
  }
});

test("Add reads complete, locale-formatted amounts without taking any fragment of an invalid one", () => {
  const previous = moneySettings();
  try {
    for (const [locale, number, expected] of [
      ["de-DE", "1.234,50", "1234.50"],
      ["de-DE", "1234", "1234"],
      ["de-DE", "12.34,50", ""],
      ["de-DE", "1.234,50.6", ""],
      ["de-DE", "19.99", "19.99"],
      ["de-DE", "1,234", ""],
      ["it-IT", "1.234", "1234"],
      ["fr-FR", "1\u202f234,50", "1234.50"],
      ["fr-FR", "1 234,50", "1234.50"],
      ["en-IN", "1,23,456.50", "123456.50"],
      ["en-US", "123,456.50", "123456.50"],
      ["en-US", "45.50", "45.50"],
      ["en-US", "lunch, 45", "45"],
    ]) {
      setMoneySettings({ locale, defaultCurrency: "INR" });
      for (const text of [`dinner ${number} INR`, `dinner ${number}`])
        assert.equal(build(text).fields.amount.value, expected, locale + ": " + text);
      assert.equal(build(`dinner ${number} EUR`).fields.currency.value, "EUR", number);
    }
  } finally {
    setMoneySettings(previous);
  }
});

test("Add reads both named month orders and a comma before a typed year", () => {
  for (const [text, date] of [
    ["Dec 28, 2026", "2026-12-28"],
    ["Dec 28,2026", "2026-12-28"],
    ["28 Dec, 2026", "2026-12-28"],
    ["Dec 28", "2027-12-28"],
    ["29 Feb 2025", "2028-01-03"],
  ]) {
    const fields = buildSentence(`on ${text} paid 700 INR`, data, {}, false, "2028-01-03").fields;
    assert.equal(fields.date.value, date, text);
    assert.equal(fields.amount.value, "700", text);
  }
  for (const [text, date, amount] of [
    ["dinner Dec 28 1500", "2027-12-28", "1500"],
    ["petrol 28 dec, 2000", "2027-12-28", "2000"],
    ["dinner on Dec 28", "2027-12-28", ""],
    ["paid June 20 for lunch", "2028-01-03", "20"],
    ["dinner 1200 may 3 of us", "2028-01-03", "1200"],
    ["gave jan 50 for dinner", "2028-01-03", "50"],
    ["paid on may 50", "2028-01-03", "50"],
  ]) {
    const { fields } = buildSentence(text, data, {}, false, "2028-01-03");
    assert.deepEqual([fields.date.value, fields.amount.value], [date, amount], text);
  }
});

test("Add infers a leap year even when Date.parse rejects an impossible day", () => {
  const parse = Date.parse;
  Date.parse = (day) => (day === "2025-02-29" ? NaN : parse(day));
  try {
    const fields = buildSentence("coffee on 29 Feb", data, {}, false, "2025-01-01").fields;
    assert.equal(fields.date.value, "2024-02-29");
    assert.equal(fields.date.source, "typed");
  } finally {
    Date.parse = parse;
  }
});
