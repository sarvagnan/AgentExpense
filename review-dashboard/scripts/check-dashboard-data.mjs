import { dashboardDataPath, guardDashboardData } from "../../scripts/dashboard-data.mjs";
guardDashboardData({ checkOnly: true });
import { auditRecords } from "./audit-provenance.mjs";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { loadExpenseStore } from "./expense-store.mjs";
import { fundedTransactions } from "./currency.mjs";
import { getBuildSnapshot } from "./build-snapshot.mjs";

const dashboardPath = dashboardDataPath("app/data/dashboard.json");
const dashboardSnap = getBuildSnapshot(dashboardPath);
const dashboard = dashboardSnap
  ? dashboardSnap.value
  : JSON.parse(await readFile(dashboardPath, "utf8"));

assert.equal(
  new Set(dashboard.transactions.map((entry) => entry.id)).size,
  dashboard.transactions.length,
  "Dashboard entry IDs are unique",
);
const {
  transactions: storeEntries,
  accounts,
  manifest,
  rules,
  rawRules,
  confirmedBalances,
  cardStatements,
} = await loadExpenseStore();
const expectedIds = [];
for (let i = 0; i < storeEntries.length; i++) {
  const entry = storeEntries[i];
  if (entry.postings.length < 3) {
    expectedIds.push(entry.id);
  } else {
    const funded = fundedTransactions(entry, accounts);
    for (let j = 0; j < funded.length; j++) expectedIds.push(funded[j].id);
  }
}
assert.deepEqual(
  dashboard.transactions.map((entry) => entry.id),
  expectedIds,
  "Dashboard IDs equal the currency-scoped non-assertion store IDs in order",
);
const reviewPath = dashboardDataPath("app/data/pending-transactions.json");
const reviewSnap = getBuildSnapshot(reviewPath);
const review = reviewSnap ? reviewSnap.value : JSON.parse(await readFile(reviewPath, "utf8"));
const dashboardIds = new Set(dashboard.transactions.map((entry) => entry.id));
assert.equal(
  new Set(review.transactions.map((entry) => entry.id)).size,
  review.transactions.length,
  "Review IDs are unique",
);
assert.ok(
  review.transactions.every((entry) => dashboardIds.has(entry.id)),
  "Review IDs are a subset of dashboard IDs",
);

console.log("Dashboard data checks passed.");

const patternsPath = dashboardDataPath("app/data/add-patterns.json");
const patternsSnap = getBuildSnapshot(patternsPath);
const audit = await auditRecords();
const patternsMeta = patternsSnap?.meta;
if (
  patternsSnap &&
  patternsMeta?.builtBy === "build-add-patterns" &&
  patternsMeta.transactions === storeEntries &&
  patternsMeta.accounts === accounts &&
  patternsMeta.manifest === manifest &&
  patternsMeta.rules === rules &&
  patternsMeta.rawRules === rawRules &&
  patternsMeta.audit === audit
) {
  const patterns = patternsSnap.value;
  assert.ok(
    patterns && typeof patterns === "object",
    "Add patterns match the selected expense store",
  );
  assert.deepEqual(
    patterns.accounts,
    Object.keys(accounts),
    "Add patterns preserve account metadata and declaration order",
  );
  assert.equal(
    patterns.rules.length,
    rawRules.length,
    "Add patterns include every rule from the selected expense store",
  );
} else {
  const { buildPatterns } = await import("./add-patterns.mjs");
  const patterns = patternsSnap
    ? patternsSnap.value
    : JSON.parse(await readFile(patternsPath, "utf8"));
  assert.deepEqual(
    patterns,
    buildPatterns(storeEntries, accounts, manifest, rules, rawRules, audit),
    "Add patterns match the selected expense store",
  );
}

assert.deepEqual(dashboard.meta.ledger, manifest, "Dashboard includes the selected manifest");
assert.deepEqual(
  dashboard.meta.accounts,
  accounts,
  "Dashboard preserves account metadata and declaration order",
);
assert.deepEqual(
  dashboard.confirmedBalances,
  confirmedBalances,
  "Dashboard carries every statement-confirmed balance assertion",
);
assert.deepEqual(
  dashboard.cardStatements,
  cardStatements,
  "Dashboard carries every filed card statement summary",
);
const storeIds = new Set(storeEntries.map((entry) => entry.id));
for (const fact of [...dashboard.confirmedBalances, ...dashboard.cardStatements]) {
  assert.equal(
    accounts[fact.account]?.currency,
    fact.currency,
    `${fact.account}: statement fact in the account's currency`,
  );
  assert.ok(
    ("totalDue" in fact ? ["card"] : ["bank", "card"]).includes(accounts[fact.account]?.kind),
    `${fact.account}: statement fact on a statement account`,
  );
}
for (const balance of dashboard.confirmedBalances)
  assert.ok(
    !storeIds.has(balance.entryId),
    "A confirmed balance is an assertion-only entry; strict hledger checks verify its amount",
  );
