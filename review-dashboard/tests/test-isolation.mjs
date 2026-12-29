import { ensureTestRoot } from "../../scripts/test-run.mjs";
ensureTestRoot();
// Test-only filesystem boundary. Production builders and servers keep their normal paths.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { DatabaseSync } from "node:sqlite";
import {
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  readlinkSync,
  realpathSync,
  rmSync,
  mkdtempSync,
} from "node:fs";
import { cp, mkdir, mkdtemp, readdir, symlink } from "node:fs/promises";
import { delimiter, dirname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const sourceApplication =
  process.env.EXPENSES_TEST_SOURCE || fileURLToPath(new URL("../../", import.meta.url));
export const sourceDashboard = join(sourceApplication, "review-dashboard");
process.env.EXPENSES_TEST_SOURCE = sourceApplication;

// Resolve existing ancestors too: /tmp/a-link/child must not escape through a symlink.
export function temporaryPath(path) {
  const target = resolve(path);
  let ancestor = target;
  while (!existsSync(ancestor)) ancestor = dirname(ancestor);
  const canonical = resolve(realpathSync(ancestor), relative(ancestor, target));
  assert.ok(
    canonical.startsWith("/tmp/") || canonical.startsWith("/private/tmp/"),
    `Test output must stay under /tmp: ${path}`,
  );
  return target;
}

const ownRoot = !process.env.EXPENSES_TEST_TMP;
export const testArtifacts = temporaryPath(
  process.env.EXPENSES_TEST_TMP || mkdtempSync("/tmp/expense-dashboard-tests-"),
);
if (ownRoot) process.once("exit", () => rmSync(testArtifacts, { recursive: true, force: true }));
mkdirSync(testArtifacts, { recursive: true });
function cachePath(name, fallback) {
  // npm may inject its ordinary home cache into lifecycle scripts. Redirect it;
  // preserve an explicitly staged cache so offline fixture commands can reuse it.
  try {
    if (process.env[name]) return temporaryPath(process.env[name]);
  } catch {
    /* An inherited home cache is not a test output directory. */
  }
  return join(testArtifacts, fallback);
}
for (const name of ["STAGE", "ADD_SHOTS", "STATEMENTS_FINISH_FIXTURE"]) {
  if (process.env[name]) temporaryPath(process.env[name]);
}
Object.assign(process.env, {
  EXPENSES_TEST_TMP: testArtifacts,
  TMPDIR: testArtifacts,
  npm_config_update_notifier: "false",
  npm_config_cache: cachePath("npm_config_cache", "npm-cache"),
  UV_CACHE_DIR: cachePath("UV_CACHE_DIR", "uv-cache"),
  NODE_COMPILE_CACHE: cachePath("NODE_COMPILE_CACHE", "node-compile-cache"),
  PYTHONDONTWRITEBYTECODE: "1",
});

export const artifactPath = (name) => temporaryPath(join(testArtifacts, name));
const ownedDirectories = new Set();
export const temporaryDirectory = async (prefix) => {
  const folder = await mkdtemp(artifactPath(prefix));
  ownedDirectories.add(folder);
  return folder;
};
process.once("exit", () => {
  for (const folder of ownedDirectories) rmSync(folder, { recursive: true, force: true });
});

const ledgerFile = "ledger/ledger.sqlite3";

/** The database's file, content and last audited change, all from one SQLite snapshot. */
function databaseSnapshot(path) {
  const stat = lstatSync(path, { bigint: true });
  const identity = `${stat.dev}:${stat.ino}`;
  let content, revision, db;
  try {
    const url = pathToFileURL(path);
    // SQLite otherwise creates WAL sidecars even for a read-only connection.
    if (!lstatSync(path + "-wal", { throwIfNoEntry: false })?.size)
      url.searchParams.set("immutable", "1");
    db = new DatabaseSync(url, { readOnly: true });
    db.exec("PRAGMA busy_timeout = 1000; BEGIN");
    content = db.serialize();
    if (db.prepare("PRAGMA application_id").get().application_id === 0x41455833)
      revision = db
        .prepare(
          `SELECT state.uuid, state.incarnation, state.change_number FROM ledger_state AS state
           JOIN changes AS change ON change.number = state.change_number
           AND change.incarnation = state.incarnation`,
        )
        .get();
  } catch {
    // An unreadable database is compared by its bytes alone.
    content = readFileSync(path);
  } finally {
    db?.close();
  }
  return {
    hash: `${identity}:${createHash("sha256").update(content).digest("hex")}`,
    identity,
    revision,
  };
}

export function snapshotData(application = sourceApplication) {
  const files = new Map();
  function visit(path) {
    const stat = lstatSync(path, { throwIfNoEntry: false });
    if (!stat) return;
    if (stat.isSymbolicLink()) files.set(relative(application, path), `link:${readlinkSync(path)}`);
    else if (stat.isDirectory())
      for (const name of readdirSync(path).sort()) visit(join(path, name));
    else if (stat.isFile())
      files.set(
        relative(application, path),
        createHash("sha256").update(readFileSync(path)).digest("hex"),
      );
  }
  for (const folder of [
    "review-dashboard/app/data",
    "review-dashboard/public/data",
    "review-dashboard/dist",
    "ledger/ledger.json",
  ])
    visit(join(application, folder));
  const path = join(application, ledgerFile);
  let database;
  if (lstatSync(path, { throwIfNoEntry: false })?.isFile()) {
    database = databaseSnapshot(path);
    files.set(ledgerFile, database.hash);
  } else visit(path);
  return { files, database };
}

export function assertDataUnchanged(before, application = sourceApplication) {
  const after = snapshotData(application);
  const [old, now] = [before.database, after.database];
  // A running server can save to the same database while these tests run.
  const saved =
    old?.revision &&
    now?.revision &&
    old.identity === now.identity &&
    old.revision.uuid === now.revision.uuid &&
    old.revision.incarnation === now.revision.incarnation &&
    old.revision.change_number < now.revision.change_number;
  const unexpected = [...new Set([...before.files.keys(), ...after.files.keys()])]
    .filter((name) => before.files.get(name) !== after.files.get(name))
    .filter((name) => !(saved && name === ledgerFile))
    .sort();
  assert.deepEqual(
    unexpected,
    [],
    `Test changed protected application/ledger files:\n${unexpected.join("\n")}`,
  );
}

const before = snapshotData();
process.once("exit", () => {
  try {
    assertDataUnchanged(before);
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
});

export async function disposableDashboard(work = undefined) {
  work = work ? temporaryPath(work) : await temporaryDirectory("dashboard-");
  const application = join(work, "application"),
    dash = join(application, "review-dashboard");
  const filter = (path) =>
    ![".venv", "__pycache__", ".source-ledger.json"].includes(path.split(sep).at(-1));
  await mkdir(application, { recursive: true });
  for (const name of [
    "scripts",
    "schema",
    "extensions",
    "migrations",
    "policy",
    "templates",
    "Makefile",
    ".node-version",
    "VERSION",
  ])
    await cp(join(sourceApplication, name), join(application, name), { recursive: true, filter });
  // Copy the source and published data; a fixture refresh/build overwrites only this copy.
  for (const name of [
    "app",
    "public",
    "scripts",
    "tests",
    "server",
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "vite.config.ts",
    "index.html",
  ]) {
    await cp(join(sourceDashboard, name), join(dash, name), { recursive: true, filter });
  }
  if (existsSync(join(sourceDashboard, "dist")))
    await cp(join(sourceDashboard, "dist"), join(dash, "dist"), { recursive: true });
  // Keep the node_modules DIRECTORY private so Vite's .vite and .vite-temp writes
  // cannot follow a whole-directory symlink back into the real checkout.
  const modules = join(dash, "node_modules");
  await mkdir(modules);
  for (const name of await readdir(join(sourceDashboard, "node_modules"))) {
    if (!name.startsWith(".vite"))
      await symlink(join(sourceDashboard, "node_modules", name), join(modules, name));
  }
  // The direct Python launcher must also activate its installed environment for
  // the ledger tools make commit/verify run (LEDGER_PYTHON), even offline.
  const venv = join(sourceDashboard, "server/.venv");
  return {
    application,
    dash,
    env: {
      ...process.env,
      VIRTUAL_ENV: venv,
      LEDGER_PYTHON: join(venv, "bin/python"),
      PATH: `${join(venv, "bin")}${delimiter}${process.env.PATH || ""}`,
      DASHBOARD_DATA_DIR: dash,
      LEDGER_DIR: resolve(process.env.LEDGER_DIR || join(sourceApplication, "ledger")),
    },
  };
}

export async function createTestServer(options = {}) {
  const { createServer } = await import("vite");
  const { dash } = await disposableDashboard();
  return createServer({ ...options, root: dash });
}
