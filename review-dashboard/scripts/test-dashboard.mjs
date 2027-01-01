import { useProjectNode } from "../../scripts/node-toolchain.mjs";
useProjectNode();
import "../../scripts/test-run.mjs";
import { mkdtempSync, rmSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { applicationRoot, ledgerRoot } from "../../scripts/project-paths.mjs";
const data = mkdtempSync(process.env.EXPENSES_TEST_TMP + "/expense-node-data-");
const env = {
  ...process.env,
  LEDGER_DIR: ledgerRoot(),
  DASHBOARD_DATA_DIR: data,
  EXPENSES_TEST_TMP: data + "/tests",
  npm_config_update_notifier: "false",
};
process.once("exit", () => rmSync(data, { recursive: true, force: true }));
/** @type {[string, string[]][]} */
const steps = [
  ["npm", ["--prefix", "review-dashboard", "run", "data"]],
  [process.execPath, ["--test", "--test-concurrency=2", "review-dashboard/tests/*.test.mjs"]],
];
for (const [command, args] of steps) {
  const result = spawnSync(command, args, { cwd: applicationRoot, env, stdio: "inherit" });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status ?? 1);
}
