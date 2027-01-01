// `make score-suggestions`: what Add would suggest for typed words the ledger has not seen, on the
// fictional ledger and cases of fixtures/suggestions.json. It prints scores and never fails on one.
import { execFileSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { sourceApplication } from "./test-isolation.mjs";
import { buildData, python, writeLedger } from "./build-data.mjs";
import { entry, posting, rule } from "./store-fixtures.mjs";
import { buildSentence } from "../app/live/builder.ts";
import { setMoneySettings } from "../scripts/formatting.mjs";

const set = JSON.parse(
  await readFile(join(sourceApplication, "fixtures/suggestions.json"), "utf8"),
);
const id = (first, index) => first + String(index).padStart(15, "0");
const ruleIds = new Map(set.rules.map((row, index) => [row.name, id("f", index)]));

/** Money from one account to another; a foreign price has the rupees that paid for it. */
function postings({ to, from, amount, currency = "INR", charged }) {
  const cost = charged ? { per: "total", amount: charged, commodity: "INR" } : null;
  const paid = charged ? posting(from, `-${charged}`) : posting(from, `-${amount}`, currency);
  return [posting(to, amount, currency, { cost }), paid];
}
const entries = set.history
  .flatMap((row) => row.dates.map((date) => ({ ...row, date })))
  .sort((a, b) => a.date.localeCompare(b.date))
  .map((row, index) => ({
    typed: row.typed,
    entry: entry({
      id: id("0", index + 1),
      date: row.date,
      description: row.name,
      postings: postings(row),
      rule: row.rule ? { id: ruleIds.get(row.rule), occurrence: row.date } : null,
    }),
  }));
const root = await writeLedger({
  accounts: {
    ...set.accounts,
    ...Object.fromEntries(
      [...set.history, ...set.rules]
        .flatMap((row) => [row.to, row.from])
        .filter((account) => /^(Expenses|Income):/.test(account))
        .map((account) => [account, {}]),
    ),
  },
  entries: entries.map((row) => row.entry),
  rules: set.rules.map((row) =>
    rule({
      id: ruleIds.get(row.name),
      date: row.date,
      description: row.name,
      postings: postings(row),
    }),
  ),
  audit: entries
    .filter((row) => row.typed)
    .map((row, index) => ({
      kind: "draft",
      time: `${row.entry.date}T12:00:00+05:30`,
      draft_id: id("d", index).padEnd(32, "0"),
      outcome: "added",
      text: row.typed,
      saved_at: null,
      pieces: null,
      files: [],
      questions: [],
      runs: [],
      proposal: null,
      doubts: [],
      check_errors: [],
      error: null,
      entry_id: row.entry.id,
    })),
});
const { dashboard, patterns } = await buildData(root, { today: set.today });
const served = JSON.parse(
  execFileSync(python, [join(sourceApplication, "scripts/bench/suggestion_lookups.py"), root], {
    input: JSON.stringify(set),
    encoding: "utf8",
  }),
);

const scores = new Map(),
  misses = [];
/** Right, wrong or nothing. Saying nothing is right when nothing should be said. */
function score(area, { kind, text }, wanted, got) {
  const result = got === wanted ? "right" : got ? "wrong" : "nothing";
  if (!wanted) area += " (none wanted)";
  for (const key of [area, `  ${kind}`]) {
    const block = key === area ? "areas" : "kinds";
    if (!scores.has(block)) scores.set(block, new Map());
    const rows = scores.get(block);
    if (!rows.has(key)) rows.set(key, { right: 0, wrong: 0, nothing: 0 });
    rows.get(key)[result]++;
  }
  if (result !== "right")
    misses.push(`${area} · “${text}”: ${got || "nothing"}, not ${wanted || "nothing"}`);
}

setMoneySettings(dashboard.meta.ledger);
const data = { ...patterns, extensions: {}, payments: dashboard.meta.accounts };
const LABELS = {
  pattern: "Add: kind of payment",
  category: "Add: category",
  pay: "Add: paid with",
  amount: "Add: amount",
  currency: "Add: currency",
  person: "Add: person",
};
set.cases.forEach((example, index) => {
  const built = buildSentence(example.text, data, {}, false, set.today);
  for (const [key, wanted] of Object.entries(example.add)) {
    let got = key === "pattern" ? built.pattern : (built.fields[key]?.value ?? "");
    if (key === "amount" && got) got = String(Number(got));
    score(LABELS[key], example, wanted, got);
  }
  const { proposed, offered, found, first } = served.cases[index];
  score("Rule: proposed", example, example.rule ?? "", proposed);
  if (example.rule)
    score(
      "Rule: in the list",
      example,
      example.rule,
      offered.includes(example.rule) ? example.rule : offered[0],
    );
  if (example.entry !== undefined) {
    score("Agent lookup: first result", example, example.entry ?? "", first);
    if (example.entry)
      score(
        "Agent lookup: in eight results",
        example,
        example.entry,
        found.includes(example.entry) ? example.entry : first,
      );
  }
});
set.payees.forEach((pair, index) => {
  const same = served.payees[index];
  const text = `${pair.payment} / ${pair.rule}`;
  score("Payee matching", { ...pair, text }, pair.same ? "same" : "", same ? "same" : "");
});

console.log(
  `Suggestions for ${set.cases.length} typed texts and ${set.payees.length} payee pairs (fictional).\n`,
);
for (const [title, block] of [
  ["By area", "areas"],
  ["By kind of case", "kinds"],
]) {
  console.log(title.padEnd(46) + "right   wrong  nothing");
  for (const [name, row] of [...scores.get(block)].sort(([a], [b]) => a.localeCompare(b)))
    console.log(
      name.padEnd(44) +
        [row.right, row.wrong, row.nothing].map((n) => String(n).padStart(7)).join(" "),
    );
  console.log();
}
console.log(`Not right (${misses.length}):\n${misses.map((line) => `- ${line}`).join("\n")}`);
