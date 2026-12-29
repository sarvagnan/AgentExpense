import { test } from "node:test";
import assert from "node:assert/strict";
import {
  openSync,
  readSync,
  closeSync,
  fstatSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";
import { brotliDecompressSync, gunzipSync } from "node:zlib";
import { sourceApplication, temporaryDirectory } from "./test-isolation.mjs";
import { buildData, buildLedger } from "./build-data.mjs";
import * as store from "./store-fixtures.mjs";

const published = (output, name) => {
  const read = (suffix) => readFileSync(join(output, "public/data", `${name}.json.${suffix}`));
  const text = gunzipSync(read("gz")).toString("utf8");
  assert.equal(brotliDecompressSync(read("br")).toString("utf8"), text, `${name}: gz and br`);
  return JSON.parse(text);
};

// The live server streams public/data while a save rebuilds it. A reader that opened the
// previous file must keep getting that whole version, never a truncated or growing one.
test("Rebuilding dashboard data replaces each published file whole, even under an open reader", async () => {
  const output = await temporaryDirectory("publish-");
  mkdirSync(join(output, "public/data"), { recursive: true });
  mkdirSync(join(output, "app/data"), { recursive: true });
  const retired = [
    "app/data/pending-transactions.json",
    "public/data/pending-transactions.json.gz",
    "public/data/pending-transactions.json.br",
  ];
  for (const path of retired) writeFileSync(join(output, path), "retired Review data");
  const readers = ["gz", "br"].map((suffix) => {
    const path = join(output, `public/data/dashboard.json.${suffix}`),
      previous = Buffer.from(`previous complete ${suffix} version`);
    writeFileSync(path, previous);
    return { path, previous, open: openSync(path, "r") };
  });
  try {
    await buildData(join(sourceApplication, "fixtures/ledgers/asha"), { output });
    for (const { path, previous, open } of readers) {
      const held = Buffer.alloc(fstatSync(open).size);
      readSync(open, held, 0, held.length, 0);
      assert.deepEqual(held, previous, "The open reader still sees the whole previous file");
      assert.notDeepEqual(readFileSync(path), previous, "New readers get the rebuilt file");
    }
  } finally {
    for (const { open } of readers) closeSync(open);
  }
  for (const path of retired) assert.equal(existsSync(join(output, path)), false);
  const names = ["add-patterns", "dashboard", "fuel-log"];
  assert.deepEqual(
    readdirSync(join(output, "public/data")).sort(),
    names.flatMap((name) => [`${name}.json.br`, `${name}.json.gz`]),
  );
  assert.deepEqual(
    published(output, "fuel-log"),
    JSON.parse(readFileSync(join(output, "app/data/fuel-log.json"), "utf8")),
  );
});

test("both add-patterns outputs keep the latest payments and every paid period", async () => {
  const output = await temporaryDirectory("publish-patterns-");
  const accounts = {
    "Assets:Cash": { kind: "cash", currency: "INR" },
    ...Object.fromEntries(["Rent", "Energy", "Club"].map((name) => [`Expenses:${name}`, {}])),
  };
  const postings = (index) => [
    store.posting(Object.keys(accounts)[index + 1], "100.00"),
    store.posting("Assets:Cash", "-100.00"),
  ];
  const names = ["Birch rent", "Hearth Energy", "New club"];
  const rules = names.map((description, index) =>
    store.rule({
      id: `f00000000000000${index + 1}`,
      description,
      date: "2026-12-01",
      amount: index === 1 ? "varies" : "fixed",
      postings: postings(index),
    }),
  );
  const entries = [8, 9, 10, 11].flatMap((month) =>
    [0, 1].map((index) => {
      const date = `2026-${String(month).padStart(2, "0")}-01`;
      return store.entry({
        id: (month * 2 + index).toString(16).padStart(16, "0"),
        date,
        description: names[index],
        notes: ["Full entry payload"],
        postings: postings(index),
        rule: { id: rules[index].id, occurrence: date },
      });
    }),
  );
  const { patterns } = await buildLedger({ accounts, entries, rules }, { output });
  const short = published(output, "add-patterns");
  const [rent, energy, club] = short.rules;
  assert.deepEqual(rent.last_payment, {
    id: "0000000000000016",
    date: "2026-11-01",
    rule: { id: rules[0].id, occurrence: "2026-11-01" },
  });
  for (const rule of [rent, energy]) {
    assert.deepEqual(
      rule.payments.map((row) => row.date),
      ["2026-09-01", "2026-10-01", "2026-11-01"],
    );
    assert.deepEqual(rule.paid_periods, ["2026-08-01", "2026-09-01", "2026-10-01", "2026-11-01"]);
  }
  assert.equal(club.last_payment, null);
  assert.deepEqual(club.payments, []);
  assert.deepEqual(short, patterns);
});
