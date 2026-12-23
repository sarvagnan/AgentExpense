// Dashboard data built as the application builds it: by the Rust core, from a ledger's documents.
import { execFileSync } from "node:child_process";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import { sourceApplication, temporaryDirectory } from "./test-isolation.mjs";
import * as store from "./store-fixtures.mjs";

const python = join(sourceApplication, "review-dashboard/server/.venv/bin/python");
const names = {
  dashboard: "dashboard",
  review: "pending-transactions",
  patterns: "add-patterns",
  fuel: "fuel-log",
};

/** Build the files of the ledger folder `root`, and read them from `output`/app/data. */
export async function buildData(root, { output, today } = {}) {
  output ??= await temporaryDirectory("dashboard-data-");
  execFileSync(python, [join(sourceApplication, "scripts/ledger/build_dashboard_data.py")], {
    env: {
      ...process.env,
      LEDGER_DIR: root,
      DASHBOARD_DATA_DIR: output,
      ...(today ? { DASHBOARD_TODAY: today } : {}),
    },
    stdio: "pipe",
  });
  const data = {};
  for (const [key, name] of Object.entries(names)) {
    const text = await readFile(join(output, "app/data", `${name}.json`), "utf8").catch((error) => {
      if (key !== "fuel" || error.code !== "ENOENT") throw error;
    });
    data[key] = text ? JSON.parse(text) : { meta: {}, entries: [] };
  }
  return data;
}

/** Write a ledger folder with these documents. Accounts and audit lines get the keys they need;
 * entries are in date order. */
export async function writeLedger({
  accounts,
  entries = [],
  rules = [],
  statements = [],
  settings,
  audit,
  prices,
  commodities = [],
  ...manifest
}) {
  const root = await temporaryDirectory("ledger-");
  const write = async (name, value) => {
    await mkdir(dirname(join(root, name)), { recursive: true });
    await writeFile(join(root, name), typeof value === "string" ? value : JSON.stringify(value));
  };
  const used = [...entries, ...rules].flatMap((row) =>
    row.postings.flatMap((posting) => [posting.commodity, posting.cost?.commodity]),
  );
  const declared = Object.values(accounts).map((metadata) => metadata.currency);
  await write("ledger.json", store.manifest(manifest));
  await write("data/accounts.json", {
    commodities: [...new Set([...commodities, ...declared, ...used])].filter(Boolean),
    accounts: store.accounts(accounts),
  });
  for (const [year, rows] of Map.groupBy(entries, (row) => row.date.slice(0, 4)))
    await write(`data/expenses/${year}.json`, rows);
  await write("data/forecast.json", rules);
  await write("data/card-statements.json", statements);
  if (settings) await write("data/recurring-settings.json", settings);
  const audited = (audit ?? []).map((row, index) =>
    JSON.stringify({ version: 1, id: String(index).padStart(32, "0"), ...row }),
  );
  if (audit) await write("data/additions/2026.jsonl", audited.join("\n") + "\n");
  if (prices) await write("data/prices/mutual-funds.prices", prices);
  if (manifest.extensions?.fuel) await write("data/fuel-log.json", { entries: [] });
  return root;
}

export const buildLedger = async (documents, options) =>
  buildData(await writeLedger(documents), options);
