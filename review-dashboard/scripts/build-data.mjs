// One immutable input snapshot, one Node process and one validated store load.
// Terminal npm run data and the server's background builder share this entry point.
if (process.env.EXPENSES_DATA_REPORT_RUNTIME === "1") {
  const { nodeRuntime } = await import("../../scripts/node-toolchain.mjs");
  console.log(`dashboard-runtime ${JSON.stringify(nodeRuntime())}`);
}
const builders = process.env.EXPENSES_DATA_BUILDERS
  ? JSON.parse(process.env.EXPENSES_DATA_BUILDERS)
  : ["copy-fuel-log", "build-dashboard-data", "build-review-data", "build-add-patterns"];
if (process.env.EXPENSES_DATA_RENAME_ONLY === "1") {
  const { dashboardDataPath, guardDashboardData } =
    await import("../../scripts/dashboard-data.mjs");
  guardDashboardData();
  const { default: assert } = await import("node:assert/strict");
  const { readFile, writeFile } = await import("node:fs/promises");
  const { loadExpenseStore } = await import("./expense-store.mjs");
  const { setBuildSnapshot } = await import("./build-snapshot.mjs");
  const { today } = await import("./date-time.mjs");
  const target = dashboardDataPath("app/data/dashboard.json");
  const dashboard = JSON.parse(await readFile(target, "utf8"));
  const { manifest } = await loadExpenseStore();
  assert.equal(dashboard.meta.today, today(), "Rename must use dashboard data for the current day");
  assert.deepEqual(
    { ...dashboard.meta.ledger, name: manifest.name },
    manifest,
    "Only the published ledger name can change",
  );
  dashboard.meta.ledger = manifest;
  dashboard.meta.generatedAt = new Date().toISOString();
  await writeFile(target, `${JSON.stringify(dashboard, null, 2)}\n`, "utf8");
  setBuildSnapshot(target, dashboard, { builtBy: "rename-only" });
}
const { enableDeferredSnapshotWrites, flushSnapshotWrites } = await import("./build-snapshot.mjs");
enableDeferredSnapshotWrites();
try {
  for (const name of [...builders, "check-dashboard-data", "compress-dashboard-data"]) {
    await import(`./${name}.mjs`);
  }
} finally {
  await flushSnapshotWrites();
}
