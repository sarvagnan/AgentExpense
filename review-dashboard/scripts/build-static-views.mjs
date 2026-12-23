import { copyFile, cp, mkdir, readdir, symlink } from "node:fs/promises";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { dashboardDataPath, guardDashboardData } from "../../scripts/dashboard-data.mjs";
import { ledgerRoot } from "../../scripts/project-paths.mjs";
import { precompressFile, precompressPath } from "./precompress-dist.mjs";

const dist = fileURLToPath(new URL("../dist/", import.meta.url));
const ledger = ledgerRoot();
// A SQLite ledger has no readable files here; the server builds its data.
const hasLedger = existsSync(ledger) && !existsSync(path.join(ledger, "ledger.sqlite3"));
if (hasLedger) guardDashboardData();
// Vite does not copy the checkout's generated public data. Publish only the selected output.
const assets = fileURLToPath(new URL("../public/", import.meta.url));
const assetNames = (await readdir(assets)).filter((name) => name !== "data");
await Promise.all(
  assetNames.map(async (name) => {
    const target = path.join(dist, name);
    await cp(path.join(assets, name), target, { recursive: true });
    precompressPath(target);
  }),
);
const views = [
  "explorer",
  "atlas",
  "journal",
  "forecast",
  "review",
  "account-summary",
  "add",
  "queue",
  "trash",
  "drafts",
  "statements",
];

// Static file servers use directory indexes and follow the relative evidence links.
await Promise.all(
  views.map(async (view) => {
    const directory = path.join(dist, view);
    const indexPath = path.join(directory, "index.html");
    await mkdir(directory, { recursive: true });
    await copyFile(path.join(dist, "index.html"), indexPath);
    precompressFile(indexPath);
  }),
);
if (hasLedger) {
  await mkdir(path.join(dist, "data"), { recursive: true });
  const dataFiles = (await readdir(dashboardDataPath("public/data"))).filter((name) =>
    /^[a-z-]+\.json\.(?:gz|br)$/.test(name),
  );
  await Promise.all(
    dataFiles.map((name) =>
      copyFile(dashboardDataPath("public/data", name), path.join(dist, "data", name)),
    ),
  );
  await symlink(path.relative(dist, path.join(ledger, "Bills")), path.join(dist, "bills"));
  const statements = path.join(dist, "statements");
  const workbooks = (await readdir(ledger)).filter((name) => /\.xlsx?$/.test(name));
  await Promise.all(
    workbooks.map((name) =>
      symlink(path.relative(statements, path.join(ledger, name)), path.join(statements, name)),
    ),
  );
  console.log(`Linked Bills and ${workbooks.length} statement workbooks.`);
}
console.log(`Created static entry pages for ${views.join(", ")}.`);
