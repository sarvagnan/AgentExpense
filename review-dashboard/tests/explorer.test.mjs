import { dashboardDataPath } from "../../scripts/dashboard-data.mjs";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createTestServer as createServer } from "./test-isolation.mjs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { loadPublishedData } from "./load-data.mjs";

const server = await createServer();
try {
  const published = await loadPublishedData(server);
  const { default: Dashboard, Explorer } = await server.ssrLoadModule("/app/dashboard.tsx");
  const data = JSON.parse(await readFile(dashboardDataPath("app/data/dashboard.json")));
  const html = renderToStaticMarkup(createElement(Dashboard, { view: "explorer" }));
  const body = html.match(/<tbody[^>]*>(.*?)<\/tbody>/s)?.[1] || "";
  const hasExpenses = data.months.some((month) => month.count > 0);
  if (!hasExpenses) {
    assert.match(html, /Nothing recorded this month yet/);
    assert.match(html, /Your spending starts here\./);
    assert.match(html, /Add your first expense/);
    assert.match(html, /See opening balances/);
    assert.doesNotMatch(html, /class="metrics"|\bspending-trend\b/);
  }
  const count = (body.match(/<tr\b/g) || []).length;
  const expected = hasExpenses
    ? data.transactions.filter(
        (t) =>
          t.month === data.meta.defaultMonth &&
          !t.postings.some((posting) => posting.account === "Equity:Opening Balances"),
      ).length
    : 0;
  assert.equal(count, expected, "Explorer must render month activity without opening balances");
  for (const month of data.months) {
    const markup = renderToStaticMarkup(
      createElement(Explorer, { month: month.month, setMonth: () => {} }),
    );
    if (!hasExpenses) {
      assert.match(markup, /Your spending starts here\./);
      assert.doesNotMatch(markup, /<tbody>|class="metrics"|\bspending-trend\b/);
      continue;
    }
    if (!month.currency) {
      assert.match(markup, /Nothing recorded this month yet/);
      assert.doesNotMatch(markup, /class="metrics"/);
      continue;
    }
    const rows = markup.match(/<tbody>(.*?)<\/tbody>/s)[1];
    assert.equal(
      (rows.match(/<tr\b/g) || []).length,
      data.transactions.filter(
        (t) =>
          t.month === month.month &&
          !t.postings.some((posting) => posting.account === "Equity:Opening Balances"),
      ).length,
      month.month,
    );
    assert.equal((markup.match(/class="sort-button"/g) || []).length, 5);
    assert.equal(
      (rows.match(/class="row-open"/g) || []).length,
      (rows.match(/<tr\b/g) || []).length,
      "Every row opens from the keyboard",
    );
    assert.match(markup, /aria-sort="descending"/);
  }
  // A link opens its entry before any spending: beside the month's entries, or without a summary.
  const { setData } = await server.ssrLoadModule("/app/data.ts");
  const linked = data.transactions.find(
    (t) => !t.postings.some((posting) => posting.account === "Equity:Opening Balances"),
  );
  const { dashboard, fuel } = published;
  for (const [months, shown] of linked
    ? [
        [dashboard.months.map((month) => ({ ...month, count: 0 })), /<tbody>/],
        [dashboard.months.filter((month) => month.month !== linked.month), /Nothing recorded/],
      ]
    : []) {
    setData({ dashboard: { ...dashboard, months }, fuel });
    globalThis.window = { history: {}, location: { search: `?entry=${linked.id}` } };
    try {
      const markup = renderToStaticMarkup(
        createElement(Explorer, { month: linked.month, setMonth: () => {} }),
      );
      assert.match(markup, shown);
      assert.match(markup, /id="transaction-inspector"/);
    } finally {
      delete globalThis.window;
    }
  }
  console.log("Explorer rendered transactions for " + data.months.length + " months.");
} finally {
  await server.close();
}
