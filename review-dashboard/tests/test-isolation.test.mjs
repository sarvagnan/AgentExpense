import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdir, readdir, rm, symlink, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import test from "node:test";
import {
  assertDataUnchanged,
  snapshotData,
  sourceDashboard,
  temporaryDirectory,
  temporaryPath,
} from "./test-isolation.mjs";

test("byte guard detects changed, added and removed data, including the exit-time failure", async (t) => {
  const application = await temporaryDirectory("guard-proof-");
  t.after(() => rm(application, { recursive: true, force: true }));
  const folder = join(application, "review-dashboard/app/data");
  await mkdir(folder, { recursive: true });
  const file = join(folder, "dashboard.json");
  await writeFile(file, "original");
  const before = snapshotData(application);
  await writeFile(file, "changed");
  assert.throws(
    () => assertDataUnchanged(before, application),
    /review-dashboard\/app\/data\/dashboard.json/,
  );
  await rm(file);
  assert.throws(() => assertDataUnchanged(before, application), /dashboard.json/);
  await writeFile(file, "original");
  await writeFile(join(folder, "unexpected.json"), "new");
  assert.throws(() => assertDataUnchanged(before, application), /unexpected.json/);
  await rm(join(folder, "unexpected.json"));
  assertDataUnchanged(before, application);

  // Simulate a suite accidentally writing its protected source data. Only this
  // disposable source root changes; use the actual exit hook, not a test double.
  const script = join(application, "bad-suite.mjs");
  await writeFile(
    script,
    `import ${JSON.stringify(new URL("./test-isolation.mjs", import.meta.url).href)};\nimport {writeFileSync} from 'node:fs';\nwriteFileSync(${JSON.stringify(file)}, 'fixture overwrite');\n`,
  );
  const child = spawnSync(process.execPath, [script], {
    env: { ...process.env, EXPENSES_TEST_SOURCE: application },
    encoding: "utf8",
  });
  assert.equal(child.status, 1, child.stderr);
  assert.match(child.stderr, /Test changed protected application\/ledger files/);
  assert.match(child.stderr, /review-dashboard\/app\/data\/dashboard.json/);
  console.log(`GUARD DEMONSTRATION: bad suite exited ${child.status}\n${child.stderr}`);
});

test("temporary outputs reject checkout paths and symlink escapes before writing", async (t) => {
  assert.throws(() => temporaryPath("/outside-test-root/new.json"), /under \/tmp/);
  const work = await temporaryDirectory("path-proof-");
  t.after(() => rm(work, { recursive: true, force: true }));
  await symlink("/etc", join(work, "escape"));
  assert.throws(() => temporaryPath(join(work, "escape", "new.json")), /under \/tmp/);
  assert.equal(temporaryPath(join(work, "new.json")), join(work, "new.json"));
});

test("the exit guard catches SQLite writes while allowing a concurrent ledger save", async (t) => {
  const application = await temporaryDirectory("ledger-guard-");
  const folder = join(application, "ledger");
  await mkdir(folder);
  const file = join(folder, "ledger.sqlite3");
  const server = new DatabaseSync(file);
  t.after(async () => {
    server.close();
    await rm(application, { recursive: true, force: true });
  });
  server.exec(`
    PRAGMA journal_mode = WAL;
    PRAGMA application_id = 0x41455833;
    CREATE TABLE ledger_state (uuid, incarnation, change_number);
    CREATE TABLE changes (number, incarnation);
    INSERT INTO ledger_state VALUES ('fixture-ledger', 'fixture-incarnation', 1);
    INSERT INTO changes VALUES (1, 'fixture-incarnation');
    CREATE TABLE entries (description);
  `);
  const before = snapshotData(application);
  server.exec("PRAGMA wal_checkpoint(TRUNCATE)");
  assertDataUnchanged(before, application);
  server.exec("UPDATE ledger_state SET change_number = 2");
  assert.throws(() => assertDataUnchanged(before, application), /ledger\/ledger\.sqlite3/);
  server.exec(`
    BEGIN;
    INSERT INTO entries VALUES ('Concurrent server save');
    INSERT INTO changes VALUES (2, 'fixture-incarnation');
    COMMIT;
  `);
  assertDataUnchanged(before, application);

  const script = join(application, "bad-suite.mjs");
  await writeFile(
    script,
    `import ${JSON.stringify(new URL("./test-isolation.mjs", import.meta.url).href)};
import { DatabaseSync } from "node:sqlite";
const db = new DatabaseSync(${JSON.stringify(file)});
db.exec("INSERT INTO entries VALUES ('Accidental fixture write')");
db.close();`,
  );
  const child = spawnSync(process.execPath, [script], {
    env: { ...process.env, EXPENSES_TEST_SOURCE: application },
    encoding: "utf8",
  });
  assert.equal(child.status, 1, child.stderr);
  assert.match(child.stderr, /ledger\/ledger\.sqlite3/);

  const missing = join(application, "empty-installation");
  const absent = snapshotData(missing);
  await mkdir(join(missing, "ledger"), { recursive: true });
  await writeFile(join(missing, "ledger", "ledger.sqlite3"), "Fictional accidental file");
  assert.throws(() => assertDataUnchanged(absent, missing), /ledger\/ledger\.sqlite3/);

  const idle = join(application, "idle-installation");
  const idleLedger = join(idle, "ledger");
  await mkdir(idleLedger, { recursive: true });
  const idleDb = new DatabaseSync(join(idleLedger, "ledger.sqlite3"));
  idleDb.exec(`
    PRAGMA journal_mode = WAL;
    CREATE TABLE ledger_state (uuid, incarnation, change_number);
  `);
  idleDb.close();
  const checkpointed = snapshotData(idle);
  assertDataUnchanged(checkpointed, idle);
  assert.deepEqual(await readdir(idleLedger), ["ledger.sqlite3"]);
});
