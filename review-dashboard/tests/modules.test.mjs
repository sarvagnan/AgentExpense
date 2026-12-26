import { sourceApplication, createTestServer, temporaryDirectory } from "./test-isolation.mjs";
import { cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { gunzipSync } from "node:zlib";
import assert from "node:assert/strict";
import { after, test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { buildData } from "./build-data.mjs";
import { buildSentence, draftPieces, availablePatterns } from "../app/live/builder.ts";
import { fuelLedgerEntry } from "../app/fuel-links.ts";
import { personaData } from "./persona-data.mjs";

const asha = await personaData("asha");
const server = await createTestServer({
  server: { middlewareMode: true, hmr: false, ws: false },
  appType: "custom",
});
after(() => server.close());

const fixtureCopy = async (name) => {
  const root = join(await temporaryDirectory(`modules-${name}-`), "ledger");
  await cp(join(sourceApplication, "fixtures/ledgers", name), root, { recursive: true });
  return root;
};

test("ledgers with every module off never read module inputs and lose stale fuel files", async () => {
  for (const name of ["jordan", "sam", "empty"]) {
    const root = await fixtureCopy(name);
    const manifest = JSON.parse(await readFile(join(root, "ledger.json"), "utf8"));
    assert.equal(manifest.modules.investments, false);
    // Present but invalid inputs must also be ignored, never used to infer a flag.
    await mkdir(join(root, "data/prices"), { recursive: true });
    for (const file of ["fuel-log.json", "prices/mutual-funds.prices", "prices/fund-sources.json"])
      await writeFile(join(root, "data", file), "invalid disabled input");
    const output = await temporaryDirectory(`modules-output-${name}-`);
    const stale = ["app/data/fuel-log.json"].concat(
      ["gz", "br"].map((suffix) => `public/data/fuel-log.json.${suffix}`),
    );
    for (const folder of ["app/data", "public/data"])
      await mkdir(join(output, folder), { recursive: true });
    for (const file of stale) await writeFile(join(output, file), "stale");
    const { dashboard, patterns } = await buildData(root, { output });
    for (const file of stale)
      await assert.rejects(readFile(join(output, file)), { code: "ENOENT" });
    assert.deepEqual(dashboard.prices, []);
    assert.ok(dashboard.transactions.every((row) => row.fuelLog === null));
    assert.deepEqual(dashboard.meta.ledger.modules, {
      weeklyReview: false,
      investments: false,
      history: { oldLedger: null },
    });
    assert.ok(!patterns.patterns.fuel);
    manifest.modules.investments = { prices: null };
    await writeFile(join(root, "ledger.json"), JSON.stringify(manifest));
    await assert.rejects(buildData(root), /price/i);
    await rm(join(root, "data/prices/mutual-funds.prices"));
    assert.deepEqual((await buildData(root)).dashboard.prices, []);
  }
});

test("manual prices produce the same dashboard data with or without an automatic source", async () => {
  const root = await fixtureCopy("asha");
  await rm(join(root, "data/prices/fund-sources.json"));
  const manifest = JSON.parse(await readFile(join(root, "ledger.json"), "utf8"));
  const build = async (source) => {
    manifest.modules.investments = { prices: source };
    await writeFile(join(root, "ledger.json"), JSON.stringify(manifest));
    const { dashboard } = await buildData(root);
    delete dashboard.meta.generatedAt;
    delete dashboard.meta.ledger.modules.investments.prices;
    return dashboard;
  };
  const configured = await build("mutual-fund-nav");
  assert.ok(configured.prices.length);
  assert.deepEqual(await build(null), configured);
  await rm(join(root, "data/prices/mutual-funds.prices"));
  assert.deepEqual((await build(null)).prices, []);
});

test("fuel on builds existing readings and refuses missing or invalid fuel data", async () => {
  const root = await fixtureCopy("asha"),
    log = join(root, "data/fuel-log.json"),
    text = await readFile(log, "utf8");
  const [unlinked, linked] = (await buildData(root)).fuel.entries;
  assert.deepEqual(
    [unlinked.currency, linked],
    ["INR", { ...JSON.parse(text).entries[1], currency: "INR" }],
  );
  const refuses = (reason) =>
    assert.rejects(buildData(root), (error) => {
      const stderr = String(error.stderr);
      assert.ok(
        stderr.includes(
          `The fuel extension is listed; supply a valid data/fuel-log.json: ${reason}`,
        ),
        stderr,
      );
      assert.doesNotMatch(stderr, /fictional private words/);
      return true;
    });
  await rm(log);
  await refuses("the file is missing.");
  await writeFile(log, "{}");
  await refuses("entries must be a list of objects.");
  // Parse errors name the problem without quoting the log's contents.
  await writeFile(log, '{"entries": [{"note": "fictional private words"}');
  await refuses("it is not valid JSON.");
});

test("fuel switches gate composer pieces, recovered edits and confirmed links", () => {
  const on = { extensions: { fuel: { ask: true } }, patterns: {}, people: [], accounts: [] };
  const off = { ...on, extensions: {} };
  assert.equal(buildSentence("fuel 100 8l 200km", on).pattern, "fuel");
  const built = buildSentence("fuel 100 8l 200km", off, {
    vehicle: "old car",
    outlet: "old outlet",
  });
  assert.equal(built.pattern, "new");
  for (const key of ["litres", "km", "vehicle", "outlet"]) assert.ok(!(key in built.fields));
  assert.deepEqual(draftPieces(built, { vehicle: "old car", outlet: "old outlet" }).edits, {});
  assert.ok(!availablePatterns(off).some((p) => p.id === "fuel"));
  const reading = asha.fuel.entries.find((row) => row.ledgerStatus === "Linked");
  assert.ok(fuelLedgerEntry(reading, asha.dashboard.transactions, on));
  assert.equal(fuelLedgerEntry(reading, asha.dashboard.transactions, off), undefined);
});

test("Fuel Log scans once and checks each reading against all candidates with its ID", async () => {
  const { setData } = await server.ssrLoadModule("/app/data.ts");
  const { default: FuelLog } = await server.ssrLoadModule("/app/review/fuel-log.tsx");
  const dashboard = structuredClone(asha.dashboard);
  const reading = asha.fuel.entries.find((row) => row.ledgerStatus === "Linked");
  const entry = fuelLedgerEntry(reading, dashboard.transactions, dashboard.meta.ledger);
  const otherTrip = { ...reading, id: "other-trip", tripKm: reading.tripKm + 1 };
  const otherEntry = {
    ...entry,
    description: "Other trip",
    fuelLog: { ...entry.fuelLog, tripKm: otherTrip.tripKm },
  };
  let visits = 0;
  const unrelated = {
    ...entry,
    get id() {
      visits++;
      return "unrelated";
    },
  };
  const render = (entries, transactions) => {
    dashboard.transactions = [unrelated, ...transactions];
    setData({ dashboard, fuel: { meta: {}, entries } });
    return renderToStaticMarkup(createElement(FuelLog, { onClose: () => {} }));
  };
  const html = render([reading, otherTrip], [entry, otherEntry]);
  assert.equal(visits, 1);
  assert.equal(html.match(/class="fuel-entry-link"/g)?.length, 2);
  assert.match(html, /title="Other trip"/);
  assert.match(render([reading], [entry, { ...entry }]), /reference unavailable/);
  assert.match(render([{ ...reading, tripKm: null }], [otherEntry]), /fuel-entry-link/);
  assert.match(render([reading], [{ ...entry, status: "Pending" }]), /reference unavailable/);
  visits = 0;
  assert.match(render([{ ...reading, ledgerStatus: "Unlinked" }], [entry]), /Unlinked/);
  assert.match(render([{ ...reading, litres: null }], [entry]), /reference unavailable/);
  assert.match(render([{ ...reading, entryId: undefined }], [entry]), /reference unavailable/);
  assert.equal(visits, 0);
  dashboard.meta.ledger.extensions = {};
  assert.match(render([reading], [entry]), /reference unavailable/);
});

test("Review and investment sections render only when enabled; unpriced units retain cost", async () => {
  const dataModule = await server.ssrLoadModule("/app/data.ts");
  const { default: Review } = await server.ssrLoadModule("/app/review/page.tsx");
  const { default: Accounts } = await server.ssrLoadModule("/app/account-summary.tsx");
  const show = ({ fuel, ...modules }, view) => {
    const data = structuredClone(asha.dashboard);
    data.meta.ledger.modules = modules;
    data.meta.ledger.extensions = fuel ? { fuel: { ask: true } } : {};
    if (modules.investments === false) data.prices = [];
    dataModule.setData({ dashboard: data, review: asha.review, fuel: asha.fuel });
    return renderToStaticMarkup(
      createElement(
        view,
        view === Review
          ? {
              live: {
                data: {
                  export_entries: {},
                  count: 0,
                  important: 0,
                  items: [],
                  entries: {},
                  decisions: {},
                  accounts: [],
                  history: [],
                },
                error: "",
                refresh: async () => null,
                receipts: { read: () => ({}), keep: () => {} },
              },
            }
          : {},
      ),
    );
  };
  assert.match(
    show({ fuel: true, investments: { prices: "mutual-fund-nav" } }, Review),
    /Fuel Log/,
  );
  const reviewOff = show({ fuel: false, investments: false, weeklyReview: false }, Review);
  assert.doesNotMatch(reviewOff, /Fuel Log|fuel-log/i);
  assert.match(reviewOff, /Weekly review/, "Manual review stays available with its schedule off.");
  assert.match(show({ investments: { prices: "mutual-fund-nav" } }, Accounts), /Investments/);
  assert.equal(
    show({ investments: { prices: null } }, Accounts),
    show({ investments: { prices: "mutual-fund-nav" } }, Accounts),
  );
  const disabled = show({ investments: false }, Accounts);
  assert.doesNotMatch(
    disabled,
    /Investments|Investment holdings|Demo Index|Market value over time/,
  );
  // Select the fund through the default account, without a browser or dev server.
  const data = structuredClone(asha.dashboard);
  const fund = Object.entries(data.meta.accounts).find(([, meta]) => meta.kind === "investment");
  const accounts = { ...data.meta.accounts };
  delete accounts[fund[0]];
  data.meta.accounts = {
    [fund[0]]: fund[1],
    ...Object.fromEntries(Object.entries(accounts).filter(([, meta]) => meta.kind !== "bank")),
  };
  data.meta.ledger.modules = { investments: { prices: null } };
  data.meta.ledger.extensions = {};
  data.prices = [];
  dataModule.setData({ dashboard: data, review: asha.review, fuel: { meta: {}, entries: [] } });
  const html = renderToStaticMarkup(createElement(Accounts));
  assert.match(html, /Showing recorded cost. No recorded prices available./);
  assert.match(html, /summary-total fund-headline">₹500.00/);
  assert.doesNotMatch(html, /Unrealised gain|Market value over time/);
  data.prices = structuredClone(asha.dashboard.prices);
  dataModule.setData({ dashboard: data, review: asha.review, fuel: { meta: {}, entries: [] } });
  const manualHtml = renderToStaticMarkup(createElement(Accounts));
  assert.match(manualHtml, /Unrealised gain|Market value over time/);
  assert.doesNotMatch(manualHtml, /No recorded prices available/);
  data.meta.ledger.modules.investments.prices = "mutual-fund-nav";
  dataModule.setData({ dashboard: data, review: asha.review, fuel: { meta: {}, entries: [] } });
  assert.equal(renderToStaticMarkup(createElement(Accounts)), manualHtml);
  const cash = Object.entries(data.meta.accounts).find(([, meta]) => meta.kind === "cash");
  data.meta.accounts = { [fund[0]]: fund[1], [cash[0]]: cash[1] };
  data.meta.ledger.modules.investments = false;
  dataModule.setData({ dashboard: data, review: asha.review, fuel: { meta: {}, entries: [] } });
  const offHtml = renderToStaticMarkup(createElement(Accounts));
  assert.match(offHtml, /<h2 tabindex="-1">Cash<\/h2>/);
  assert.doesNotMatch(offHtml, /Account not found|Demo Index/);
});

test("runtime loader fetches only dashboard eagerly and lazy-loads fuel per generation", async () => {
  const dataModule = await server.ssrLoadModule("/app/data.ts");
  const { default: FuelLog } = await server.ssrLoadModule("/app/review/fuel-log.tsx");
  const original = globalThis.fetch;
  try {
    for (const enabled of [false, true]) {
      const data = structuredClone(asha.dashboard);
      data.meta.ledger.extensions = enabled ? { fuel: { ask: true } } : {};
      const requested = [];
      let status = {
        version: enabled ? 2 : 1,
        epoch: "lazy-fuel-test",
        generation: enabled ? "gen-fuel-on-1" : "gen-fuel-off",
        data_stale: false,
        updating: false,
      };
      globalThis.fetch = async (url) => {
        const href = String(url);
        requested.push(href);
        if (href.endsWith("api/data-status")) return Response.json(status);
        return new Response(
          JSON.stringify(
            href.includes("pending-transactions")
              ? asha.review
              : href.includes("fuel-log")
                ? asha.fuel
                : data,
          ),
        );
      };
      await dataModule.loadData();
      assert.equal(
        requested.some((url) => url.includes("pending-transactions")),
        false,
        "loadData never fetches dead pending-transactions.json.gz",
      );
      assert.equal(
        requested.some((url) => url.includes("fuel-log")),
        false,
        "loadData never eagerly fetches fuel-log.json.gz",
      );
      assert.equal(
        requested.filter((url) => url.includes("dashboard.json.gz")).length,
        1,
        "loadData fetches dashboard.json.gz",
      );
      assert.equal(dataModule.fuel.entries.length, 0);
      if (!enabled) {
        const result = await dataModule.loadFuelLog();
        assert.equal(result.entries.length, 0);
        assert.equal(
          requested.some((url) => url.includes("fuel-log")),
          false,
          "Non-fuel ledgers never fetch fuel-log.json.gz",
        );
        continue;
      }

      // Fuel-enabled ledger: before loadFuelLog, FuelLog shows a loading state rather than an empty table.
      assert.equal(dataModule.isFuelLogLoaded(), false);
      assert.match(
        renderToStaticMarkup(createElement(FuelLog, { onClose: () => {} })),
        /Loading fuel log/,
      );

      let notifications = 0;
      const off = dataModule.subscribeData(() => notifications++);
      try {
        const loaded = await dataModule.loadFuelLog();
        assert.equal(loaded.entries.length, asha.fuel.entries.length);
        assert.equal(dataModule.fuel.entries.length, asha.fuel.entries.length);
        assert.equal(dataModule.isFuelLogLoaded(), true);
        assert.equal(notifications, 1);
        assert.deepEqual(
          requested.filter((url) => url.includes("fuel-log")),
          ["/api/data/gen-fuel-on-1/fuel-log.json.gz"],
        );
        assert.match(
          renderToStaticMarkup(createElement(FuelLog, { onClose: () => {} })),
          /Date \/ Ledger/,
        );

        // Cached within the same generation: no extra fetch or notification.
        const cached = await dataModule.loadFuelLog();
        assert.equal(cached, loaded);
        assert.equal(requested.filter((url) => url.includes("fuel-log")).length, 1);
        assert.equal(notifications, 1);

        // New generation invalidates the cached fuel log and fetches the new generation URL.
        status = { ...status, version: 3, generation: "gen-fuel-on-2" };
        await dataModule.loadData();
        assert.equal(dataModule.isFuelLogLoaded(), false);
        assert.equal(requested.filter((url) => url.includes("fuel-log")).length, 1);
        await dataModule.loadFuelLog();
        assert.deepEqual(
          requested.filter((url) => url.includes("fuel-log")),
          ["/api/data/gen-fuel-on-1/fuel-log.json.gz", "/api/data/gen-fuel-on-2/fuel-log.json.gz"],
        );
      } finally {
        off();
      }

      // Direct setData with populated fuel serves SSR/unit tests without fetching.
      requested.length = 0;
      dataModule.setData({ dashboard: data, review: asha.review, fuel: asha.fuel });
      assert.equal(dataModule.isFuelLogLoaded(), true);
      assert.equal((await dataModule.loadFuelLog()).entries.length, asha.fuel.entries.length);
      assert.equal(requested.length, 0);
    }

    // The short form the browser fetches becomes the complete document again.
    const output = await temporaryDirectory("modules-wire-");
    const { dashboard } = await buildData(asha.root, { output });
    const packed = JSON.parse(
      gunzipSync(await readFile(join(output, "public/data/dashboard.json.gz"))),
    );
    assert.equal(packed.v, 2);
    globalThis.fetch = async (url) => {
      if (String(url).endsWith("api/data-status")) {
        return Response.json({
          version: 4,
          epoch: "lazy-fuel-test",
          generation: "gen-packed-v2",
          data_stale: false,
          updating: false,
        });
      }
      return new Response(JSON.stringify(packed));
    };
    await dataModule.loadData();
    assert.deepEqual(dataModule.dashboard, dashboard);
  } finally {
    globalThis.fetch = original;
  }
});
