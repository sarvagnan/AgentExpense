import assert from "node:assert/strict";
import { test } from "node:test";
import { execFileSync, spawnSync } from "node:child_process";
import { cp, readFile, writeFile, symlink, readdir, realpath } from "node:fs/promises";
import { join, relative } from "node:path";
import {
  disposableDashboard,
  temporaryDirectory,
  sourceApplication,
  snapshotData,
} from "./test-isolation.mjs";

async function bytes(root) {
  const result = {};
  async function visit(folder) {
    for (const item of await readdir(folder, { withFileTypes: true })) {
      const file = join(folder, item.name);
      if (item.isDirectory()) await visit(file);
      else result[relative(root, file)] = (await readFile(file)).toString("base64");
    }
  }
  await visit(root);
  return result;
}
async function fixture() {
  const copy = await disposableDashboard(),
    ledger = join(copy.application, "ledger");
  await cp(join(sourceApplication, "fixtures/ledgers/empty"), ledger, { recursive: true });
  const out = await temporaryDirectory("provenance-output-");
  const env = { ...copy.env, LEDGER_DIR: ledger, DASHBOARD_DATA_DIR: out };
  const run = (overrides = {}) =>
    spawnSync(
      copy.env.LEDGER_PYTHON,
      [join(copy.application, "scripts/ledger/build_dashboard_data.py")],
      { env: { ...env, ...overrides }, encoding: "utf8" },
    );
  const build = (overrides) => {
    const result = run(overrides);
    assert.equal(result.status, 0, result.stderr);
  };
  return { ...copy, ledger, out, env, run, build };
}

test("the builder refuses a different ledger's output before changing any bytes", async () => {
  const f = await fixture();
  f.build();
  const other = join(f.application, "other");
  await cp(f.ledger, other, { recursive: true });
  const before = await bytes(f.out);
  const refused = f.run({ LEDGER_DIR: other });
  assert.notEqual(refused.status, 0);
  assert.match(refused.stderr, /DASHBOARD_DATA_DIR.*DASHBOARD_DATA_REPLACE=1/);
  assert.deepEqual(await bytes(f.out), before);
});
test("redirected outputs leave defaults identical; replacement removes old data and updates provenance", async () => {
  const f = await fixture(),
    before = snapshotData(f.application);
  f.build();
  assert.deepEqual(snapshotData(f.application), before);
  assert.ok((await bytes(f.out))["public/data/dashboard.json.gz"]);
  const built = JSON.parse(await readFile(join(f.out, "app/data/dashboard.json")));
  assert.deepEqual(
    built.meta.currencyMinorUnits,
    JSON.parse(await readFile(join(sourceApplication, "schema/currency-minor-units.json"))),
  );
  const other = join(f.application, "other");
  await cp(f.ledger, other, { recursive: true });
  await writeFile(join(f.out, "public/data/old-ledger.json"), "old");
  f.build({ LEDGER_DIR: other, DASHBOARD_DATA_REPLACE: "1" });
  const files = await bytes(f.out);
  assert.ok(!files["public/data/old-ledger.json"]);
  assert.deepEqual(JSON.parse(await readFile(join(f.out, "app/data/.source-ledger.json"))), {
    format: 1,
    ledger: await realpath(other),
  });
});
test("default folders work without a stamp and with a matching stamp; symlink ledger is the same source", async () => {
  const f = await fixture();
  f.build({ DASHBOARD_DATA_DIR: "" });
  f.build({ DASHBOARD_DATA_DIR: "" });
  const alias = join(f.application, "ledger-alias");
  await symlink(f.ledger, alias);
  const before = await readFile(join(f.dash, "app/data/.source-ledger.json"));
  f.build({ DASHBOARD_DATA_DIR: "", LEDGER_DIR: alias });
  assert.deepEqual(await readFile(join(f.dash, "app/data/.source-ledger.json")), before);
});
test("npm prefix preserves relative output paths from its caller", async () => {
  const f = await fixture();
  execFileSync("npm", ["--prefix", f.dash, "run", "data"], {
    cwd: f.application,
    env: {
      ...f.env,
      DASHBOARD_DATA_DIR: "relative-output",
      UV_PROJECT_ENVIRONMENT: join(sourceApplication, "review-dashboard/server/.venv"),
      UV_NO_SYNC: "1",
    },
    stdio: "pipe",
  });
  assert.ok((await bytes(join(f.application, "relative-output")))["public/data/dashboard.json.gz"]);
});
test("unreadable provenance fails closed and explicit replacement recovers it", async () => {
  const f = await fixture();
  f.build();
  const stamp = join(f.out, "app/data/.source-ledger.json");
  await writeFile(stamp, "{");
  const before = await bytes(f.out),
    failed = f.run();
  assert.notEqual(failed.status, 0);
  assert.match(failed.stderr, /DASHBOARD_DATA_REPLACE=1/);
  assert.deepEqual(await bytes(f.out), before);
  f.build({ DASHBOARD_DATA_REPLACE: "1" });
  assert.equal(JSON.parse(await readFile(stamp)).format, 1);
});
