import { dashboardDataPath, guardDashboardData } from "../../scripts/dashboard-data.mjs";
guardDashboardData();
import { mkdir, readFile, writeFile, rename, rm } from "node:fs/promises";
import { promisify } from "node:util";
import { brotliCompress, constants, gzip } from "node:zlib";

import { hasExtension, readManifest } from "./ledger-manifest.mjs";
import { packDashboard } from "./dashboard-wire.mjs";
import { flushSnapshotWrites, getBuildSnapshot } from "./build-snapshot.mjs";

const gzipAsync = promisify(gzip);
const brotliCompressAsync = promisify(brotliCompress);

const dashboardSnap = getBuildSnapshot(dashboardDataPath("app/data/dashboard.json"));
const manifest = dashboardSnap?.value?.meta?.ledger ?? (await readManifest());
const fuel = hasExtension(manifest, "fuel");
if (!fuel) {
  await Promise.all([
    rm(dashboardDataPath("public/data/fuel-log.json.gz"), { force: true }),
    rm(dashboardDataPath("public/data/fuel-log.json.br"), { force: true }),
  ]);
}

// Tailscale Serve sends static files uncompressed, so publish gzip copies for the app to fetch and decompress,
// and Brotli sidecars for the live server to stream directly when the client accepts br.
const target = dashboardDataPath("public/data/");
await mkdir(target, { recursive: true });

// The live server streams these files while a save rebuilds them: replace each one whole.
async function writeAtomic(destination, bytes) {
  const temporary = `${destination}.${process.pid}.tmp`;
  try {
    await writeFile(temporary, bytes);
    await rename(temporary, destination);
  } finally {
    await rm(temporary, { force: true });
  }
}

const names = ["dashboard", "pending-transactions", ...(fuel ? ["fuel-log"] : []), "add-patterns"];

function slimRulePayment(payment) {
  if (!payment || typeof payment !== "object") return null;
  return {
    id: payment.id,
    date: payment.date,
    ...(payment.rule ? { rule: payment.rule } : {}),
  };
}

function recentRulePayments(payments) {
  if (payments.length <= 3) return payments;
  const indexed = payments.map((payment, index) => ({ payment, index }));
  indexed.sort(
    (a, b) =>
      String(a.payment?.date || "").localeCompare(String(b.payment?.date || "")) ||
      a.index - b.index,
  );
  return indexed.slice(-3).map(({ payment }) => payment);
}

// Keep app/data/*.json canonical while encoding compact dashboard wire data and trimming
// full-history rule payment arrays from the wire files fetched by the browser.
function wirePayload(name, parsed, snapMeta) {
  if (name === "dashboard") {
    return packDashboard(parsed, { trustCanonical: snapMeta?.builtBy === "build-dashboard-data" });
  }
  if (name !== "add-patterns" || !parsed || !Array.isArray(parsed.rules)) return parsed;
  return {
    ...parsed,
    rules: parsed.rules.map((rule) => ({
      ...rule,
      last_payment: slimRulePayment(rule.last_payment),
      ...(Array.isArray(rule.payments) ? { payments: recentRulePayments(rule.payments) } : {}),
    })),
  };
}

const results = await Promise.all(
  names.map(async (name) => {
    const sourcePath = dashboardDataPath("app/data", `${name}.json`);
    const snap = getBuildSnapshot(sourcePath);
    const parsed = snap ? snap.value : JSON.parse(await readFile(sourcePath, "utf8"));
    const raw = Buffer.from(JSON.stringify(wirePayload(name, parsed, snap?.meta)), "utf8");
    const [gzipped, brotli] = await Promise.all([
      gzipAsync(raw, { level: 6 }),
      brotliCompressAsync(raw, {
        params: {
          [constants.BROTLI_PARAM_QUALITY]: 6,
          [constants.BROTLI_PARAM_SIZE_HINT]: raw.length,
        },
      }),
    ]);
    await flushSnapshotWrites();
    await Promise.all([
      writeAtomic(dashboardDataPath("public/data", `${name}.json.gz`), gzipped),
      writeAtomic(dashboardDataPath("public/data", `${name}.json.br`), brotli),
    ]);
    return { name, gz: gzipped.length, br: brotli.length };
  }),
);

let totalGz = 0;
let totalBr = 0;
for (const { name, gz, br } of results) {
  totalGz += gz;
  totalBr += br;
  console.log(
    `Wrote public/data/${name}.json.gz (${(gz / 1024).toFixed(1)} KB) and .br (${(br / 1024).toFixed(1)} KB)`,
  );
}
console.log(
  `Compressed dashboard data: ${(totalGz / 1024).toFixed(1)} KB gz, ${(totalBr / 1024).toFixed(1)} KB br`,
);
