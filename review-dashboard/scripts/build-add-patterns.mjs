import { dashboardDataPath, guardDashboardData } from "../../scripts/dashboard-data.mjs";
guardDashboardData();
import { auditRecords } from "./audit-provenance.mjs";
import { mkdir } from "node:fs/promises";
import { loadExpenseStore } from "./expense-store.mjs";
import { buildPatterns } from "./add-patterns.mjs";
import { setBuildSnapshot, writeSnapshotFile } from "./build-snapshot.mjs";
const { transactions, rules, rawRules, accounts, manifest } = await loadExpenseStore();
const audit = await auditRecords();
const patterns = buildPatterns(transactions, accounts, manifest, rules, rawRules, audit);
const outputPath = dashboardDataPath("app/data/add-patterns.json");
await mkdir(dashboardDataPath("app/data/"), { recursive: true });
setBuildSnapshot(outputPath, patterns, {
  builtBy: "build-add-patterns",
  transactions,
  accounts,
  manifest,
  rules,
  rawRules,
  audit,
});
await writeSnapshotFile(outputPath, JSON.stringify(patterns, null, 2) + "\n");
console.log("Built Add pattern statistics from the expense store.");
