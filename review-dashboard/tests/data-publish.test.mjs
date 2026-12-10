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
