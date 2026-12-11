import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  mkdtempSync,
  openSync,
  readSync,
  closeSync,
  fstatSync,
  readFileSync,
  readdirSync,
  writeFileSync,
  mkdirSync,
  rmSync,
} from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { brotliDecompressSync, gunzipSync } from "node:zlib";
import { DASHBOARD_WIRE_VERSION, unpackDashboard } from "../scripts/dashboard-wire.mjs";
import { sourceApplication } from "./test-isolation.mjs";

// The live server streams public/data while a save rebuilds it. A reader that opened the
// previous file must keep getting that whole version, never a truncated or growing one.
test("Rebuilding dashboard data replaces each published file whole, even under an open reader", () => {
  const out = mkdtempSync(join(process.env.EXPENSES_TEST_TMP || "/tmp", "expense-publish-"));
  try {
    mkdirSync(join(out, "app/data"), { recursive: true });
    for (const name of ["dashboard", "pending-transactions", "fuel-log", "add-patterns"])
      writeFileSync(join(out, "app/data", name + ".json"), JSON.stringify({ fictional: name }));
    mkdirSync(join(out, "public/data"), { recursive: true });
    const publishedGz = join(out, "public/data/dashboard.json.gz"),
      publishedBr = join(out, "public/data/dashboard.json.br"),
      previousGz = Buffer.from("previous complete gzip version"),
      previousBr = Buffer.from("previous complete brotli version");
    writeFileSync(publishedGz, previousGz);
    writeFileSync(publishedBr, previousBr);
    const readerGz = openSync(publishedGz, "r");
    const readerBr = openSync(publishedBr, "r");
    try {
      const script = fileURLToPath(
        new URL("../scripts/compress-dashboard-data.mjs", import.meta.url),
      );
      const run = spawnSync(process.execPath, [script], {
        env: { ...process.env, DASHBOARD_DATA_DIR: out },
        encoding: "utf8",
      });
      assert.equal(run.status, 0, run.stderr);
      const heldGz = Buffer.alloc(fstatSync(readerGz).size);
      readSync(readerGz, heldGz, 0, heldGz.length, 0);
      assert.deepEqual(heldGz, previousGz, "The open gz reader still sees the whole previous file");
      const heldBr = Buffer.alloc(fstatSync(readerBr).size);
      readSync(readerBr, heldBr, 0, heldBr.length, 0);
      assert.deepEqual(heldBr, previousBr, "The open br reader still sees the whole previous file");
      assert.notDeepEqual(
        readFileSync(publishedGz),
        previousGz,
        "New gz readers get the rebuilt file",
      );
      assert.notDeepEqual(
        readFileSync(publishedBr),
        previousBr,
        "New br readers get the rebuilt file",
      );
      const published = readdirSync(join(out, "public/data")).sort();
      assert.deepEqual(
        published.filter((name) => !name.endsWith(".json.gz") && !name.endsWith(".json.br")),
        [],
        "No temporary files are left behind",
      );
      const gzNames = published
        .filter((name) => name.endsWith(".json.gz"))
        .map((name) => name.slice(0, -".json.gz".length));
      const brNames = published
        .filter((name) => name.endsWith(".json.br"))
        .map((name) => name.slice(0, -".json.br".length));
      assert.deepEqual(brNames, gzNames, "Every .json.gz has a matching .json.br sidecar");
      for (const name of gzNames) {
        const expected = readFileSync(join(out, "app/data", `${name}.json`), "utf8");
        const fromGz = gunzipSync(
          readFileSync(join(out, "public/data", `${name}.json.gz`)),
        ).toString("utf8");
        const fromBr = brotliDecompressSync(
          readFileSync(join(out, "public/data", `${name}.json.br`)),
        ).toString("utf8");
        assert.equal(fromGz, expected, `${name}.json.gz decompresses to canonical JSON`);
        assert.equal(fromBr, expected, `${name}.json.br decompresses to identical JSON`);
      }
    } finally {
      closeSync(readerGz);
      closeSync(readerBr);
    }
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});

test("Compressing add-patterns slims wire rule history while leaving app/data/add-patterns.json canonical", () => {
  const out = mkdtempSync(join(process.env.EXPENSES_TEST_TMP || "/tmp", "expense-patterns-slim-"));
  try {
    mkdirSync(join(out, "app/data"), { recursive: true });
    for (const name of ["dashboard", "pending-transactions", "fuel-log"])
      writeFileSync(join(out, "app/data", name + ".json"), JSON.stringify({ fictional: name }));
    const canonical = {
      patterns: { dining: { count: 2 } },
      people: [],
      accounts: ["Assets:Cash"],
      payments: {},
      merchants: {},
      rules: [
        {
          id: "fixed-rule",
          description: "Birch rent",
          date: "2026-12-01",
          next_due: "2026-12-01",
          amount: "fixed",
          postings: [{ account: "Expenses:Rent", amount: "100.00", commodity: "USD" }],
          last_payment: {
            id: "pay-4",
            date: "2026-11-01",
            description: "Birch rent",
            postings: [{ account: "Expenses:Rent", amount: 100 }],
            notes: ["Full entry payload"],
            rule: { id: "fixed-rule", occurrence: "2026-11-01" },
          },
          payments: [
            { id: "pay-1", date: "2026-08-01" },
            { id: "pay-2", date: "2026-09-01" },
            { id: "pay-3", date: "2026-10-01" },
            {
              id: "pay-4",
              date: "2026-11-01",
              rule: { id: "fixed-rule", occurrence: "2026-11-01" },
            },
          ],
        },
        {
          id: "varying-rule",
          description: "Hearth Energy",
          date: "2026-12-10",
          next_due: "2026-12-10",
          amount: "varies",
          bill: null,
          postings: [{ account: "Expenses:Utilities", amount: "50.00", commodity: "USD" }],
          last_payment: {
            id: "var-4",
            date: "2026-11-10",
            description: "Hearth Energy",
            postings: [{ account: "Expenses:Utilities", amount: 55 }],
          },
          // Varying rules in add-patterns.mjs are sorted newest-first.
          payments: [
            { id: "var-4", date: "2026-11-10" },
            { id: "var-3", date: "2026-10-10" },
            { id: "var-2", date: "2026-09-10" },
            { id: "var-1", date: "2026-08-10" },
          ],
          varying: {
            history: [{ id: "var-4", date: "2026-11-10", amount: "55" }],
            min: "50",
            max: "60",
          },
        },
        {
          id: "unpaid-rule",
          description: "New club",
          date: "2026-12-15",
          last_payment: null,
          payments: [],
        },
      ],
    };
    const canonicalPath = join(out, "app/data/add-patterns.json");
    const canonicalText = JSON.stringify(canonical, null, 2);
    writeFileSync(canonicalPath, canonicalText);
    const script = fileURLToPath(
      new URL("../scripts/compress-dashboard-data.mjs", import.meta.url),
    );
    const run = spawnSync(process.execPath, [script], {
      env: { ...process.env, DASHBOARD_DATA_DIR: out },
      encoding: "utf8",
    });
    assert.equal(run.status, 0, run.stderr);
    assert.equal(
      readFileSync(canonicalPath, "utf8"),
      canonicalText,
      "app/data/add-patterns.json stays canonical on disk",
    );
    const fromGz = JSON.parse(
      gunzipSync(readFileSync(join(out, "public/data/add-patterns.json.gz"))).toString("utf8"),
    );
    const fromBr = JSON.parse(
      brotliDecompressSync(readFileSync(join(out, "public/data/add-patterns.json.br"))).toString(
        "utf8",
      ),
    );
    assert.deepEqual(fromBr, fromGz);
    assert.deepEqual(fromGz.rules[0].last_payment, {
      id: "pay-4",
      date: "2026-11-01",
      rule: { id: "fixed-rule", occurrence: "2026-11-01" },
    });
    assert.deepEqual(
      fromGz.rules[0].payments.map((p) => p.id),
      ["pay-2", "pay-3", "pay-4"],
    );
    assert.deepEqual(fromGz.rules[1].last_payment, { id: "var-4", date: "2026-11-10" });
    assert.deepEqual(
      fromGz.rules[1].payments.map((p) => p.id),
      ["var-2", "var-3", "var-4"],
      "Descending varying payments keep the 3 most recent entries",
    );
    assert.deepEqual(fromGz.rules[1].varying, canonical.rules[1].varying);
    assert.equal(fromGz.rules[2].last_payment, null);
    assert.deepEqual(fromGz.rules[2].payments, []);
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});

test("Compressing canonical dashboard.json publishes compact wire v2 while leaving app/data canonical", () => {
  const out = mkdtempSync(join(process.env.EXPENSES_TEST_TMP || "/tmp", "expense-dashboard-wire-"));
  try {
    const ledger = join(sourceApplication, "fixtures/ledgers/asha");
    const env = { ...process.env, LEDGER_DIR: ledger, DASHBOARD_DATA_DIR: out };
    const scriptsDir = fileURLToPath(new URL("../scripts/", import.meta.url));
    for (const name of [
      "copy-fuel-log.mjs",
      "build-dashboard-data.mjs",
      "build-review-data.mjs",
      "build-add-patterns.mjs",
    ]) {
      const build = spawnSync(process.execPath, [join(scriptsDir, name)], {
        env,
        encoding: "utf8",
      });
      assert.equal(build.status, 0, build.stderr);
    }
    const canonicalPath = join(out, "app/data/dashboard.json");
    const canonicalText = readFileSync(canonicalPath, "utf8");
    const canonical = JSON.parse(canonicalText);

    const run = spawnSync(process.execPath, [join(scriptsDir, "compress-dashboard-data.mjs")], {
      env,
      encoding: "utf8",
    });
    assert.equal(run.status, 0, run.stderr);
    assert.equal(
      readFileSync(canonicalPath, "utf8"),
      canonicalText,
      "app/data/dashboard.json stays canonical on disk",
    );

    const fromGzText = gunzipSync(
      readFileSync(join(out, "public/data/dashboard.json.gz")),
    ).toString("utf8");
    const fromBrText = brotliDecompressSync(
      readFileSync(join(out, "public/data/dashboard.json.br")),
    ).toString("utf8");
    assert.equal(fromBrText, fromGzText, "dashboard.json.br and .gz carry identical wire JSON");

    const wire = JSON.parse(fromGzText);
    assert.equal(wire.v, DASHBOARD_WIRE_VERSION);
    assert.equal(Object.hasOwn(wire, "months"), false, "months omitted in wire format");
    assert.equal(
      Object.hasOwn(wire, "forecast"),
      false,
      "duplicate forecast omitted in wire format",
    );
    assert.equal(
      Object.hasOwn(wire.meta, "currencyMinorUnits"),
      false,
      "default currencyMinorUnits omitted in wire format",
    );
    for (const tx of canonical.transactions) {
      assert.ok(fromGzText.includes(tx.id), `wire payload retains entry id ${tx.id} verbatim`);
    }
    assert.deepStrictEqual(unpackDashboard(wire), canonical);
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});
