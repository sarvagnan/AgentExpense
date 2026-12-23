import { dashboardDataPath } from "../../scripts/dashboard-data.mjs";
import "./test-isolation.mjs";
import path from "node:path";
import { ledgerRoot } from "../../scripts/project-paths.mjs";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import test from "node:test";

const ledger = path.join(ledgerRoot(), "expense_ledger.ledger");
const quantity = (amount) =>
  Number(amount.aquantity.decimalMantissa) / 10 ** amount.aquantity.decimalPlaces;

test("every forecast occurrence matches hledger in date, description and posted amounts", async () => {
  const data = JSON.parse(await readFile(dashboardDataPath("app/data/dashboard.json")));
  const { start, end } = data.forecast;
  const expected = JSON.parse(
    execFileSync(
      process.env.HLEDGER_BIN || "hledger",
      // --cost: a payment in another currency counts at what it cost, as in the forecast.
      [
        "-f",
        ledger,
        "print",
        "--cost",
        `--forecast=${start}..${end}`,
        `date:${start}..${end}`,
        "-O",
        "json",
      ],
      { encoding: "utf8", maxBuffer: 16 * 1024 * 1024 },
    ),
  )
    .filter((row) => /^forecast item: /m.test(row.tcomment))
    // Periodic journal templates have no header description; this comment is the stored description.
    .map((row) => ({
      key: `${row.tdate} ${row.tcomment.match(/^forecast item: (.*)$/m)?.[1]}`,
      amounts: row.tpostings
        .filter((posting) => posting.paccount.startsWith("Expenses"))
        .flatMap((posting) => posting.pamount.map(quantity)),
    }));
  const items = data.forecasts.flatMap((forecast) => forecast.items);
  assert.deepEqual(
    items.map((item) => `${item.date} ${item.description}`).sort(),
    expected.map((row) => row.key).sort(),
  );
  for (const item of items.filter((row) => row.kind === "Expense"))
    assert.ok(
      expected.some(
        (row) =>
          row.key === `${item.date} ${item.description}` &&
          row.amounts.includes(item.signedExpense),
      ),
      `${item.date} ${item.description}`,
    );
});
