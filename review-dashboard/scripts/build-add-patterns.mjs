import { dashboardDataPath, guardDashboardData } from "../../scripts/dashboard-data.mjs";
guardDashboardData();
import { auditRecords } from "./audit-provenance.mjs";
import { writeFile, mkdir } from "node:fs/promises";
import { loadExpenseStore } from "./expense-store.mjs";
import { buildPatterns } from "./add-patterns.mjs";
const { transactions, rules, rawRules, accounts, manifest } = await loadExpenseStore();
await mkdir(dashboardDataPath("app/data/"), { recursive: true });
await writeFile(
  dashboardDataPath("app/data/add-patterns.json"),
  JSON.stringify(
    buildPatterns(transactions, accounts, manifest, rules, rawRules, await auditRecords()),
    null,
    2,
  ) + "\n",
);
console.log("Built Add pattern statistics from the expense store.");
