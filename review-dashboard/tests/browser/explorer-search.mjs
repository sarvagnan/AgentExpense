import assert from "node:assert/strict";
import { gunzipSync, gzipSync } from "node:zlib";
import { forward, fullBodyRequestHeaders, replacementHeaders } from "./held.mjs";

const OLDER = 240;

/** Adds a long fictional history before the persona's entries. `real` stays editable on the server. */
function lengthen(wire) {
  const real = wire.transactions.findLast(
    ([, , , postings]) =>
      postings.length === 3 &&
      typeof postings[0] === "number" &&
      wire.a[postings[0]].startsWith("Expenses:") &&
      postings[2] > 0,
  );
  const [to, from] = real[3];
  const word = real[2].split(" ")[0];
  const older = Array.from({ length: OLDER }, (_, index) => {
    const day = new Date(Date.UTC(2024, 0, 1 + index)).toISOString().slice(0, 10);
    return [
      `00000000e5ea${index.toString(16).padStart(4, "0")}`,
      day,
      `${word} visit`,
      [to, from, 10 + index],
    ];
  });
  Object.assign(older[200], { 2: "Parcel desk", 3: [to, from, 4321.25] });
  older[200].push({ n: ["Ask Théo about the blue parcel"], rf: ["PAY-7712046"] });
  wire.transactions.unshift(...older);
  return { id: real[0], word, account: wire.a[from] };
}

export async function runExplorerSearch({ page: owner, persona, width, base, expect, record }) {
  if (persona === "empty") return;
  const page = await owner.context().newPage();
  const failures = [];
  let real;
  await page.route(
    "**/dashboard.json.gz",
    forward(
      page,
      async (response, route) => {
        const wire = JSON.parse(gunzipSync(await response.body()));
        real = lengthen(wire);
        await route.fulfill({
          response,
          headers: replacementHeaders(response.headers()),
          body: gzipSync(JSON.stringify(wire)),
        });
      },
      { failures, fetch: (request) => ({ headers: fullBodyRequestHeaders(request.headers()) }) },
    ),
  );
  await page.addInitScript(() => {
    // Every amount a row shows is formatted once, so this counts the rows drawn.
    const format = Object.getOwnPropertyDescriptor(Intl.NumberFormat.prototype, "format");
    window.amountsDrawn = 0;
    Object.defineProperty(Intl.NumberFormat.prototype, "format", {
      ...format,
      get() {
        window.amountsDrawn++;
        return format.get.call(this);
      },
    });
  });
  const open = async (path) => {
    await page.goto(base + path);
    await expect(page.locator(".content h1").first()).toBeVisible();
    await expect(page.locator(".loading-state")).toHaveCount(0);
  };
  const parameter = (name) => new URL(page.url()).searchParams.get(name);
  try {
    await open("explorer/?month=2026-10");
    const search = page.locator("#explorer-search"),
      list = page.locator(".entries-panel"),
      rows = list.locator("tbody tr"),
      total = list.locator(".matching-total"),
      month = page.getByRole("combobox", { name: "Month", exact: true });
    await expect(page.locator(".metrics")).toBeVisible();
    await expect(list.locator(".search-filters")).toHaveCount(0);

    // Typing looks through every month, and keeps the field in place.
    await search.click();
    await page.keyboard.type("PARCEL theo");
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText(/19 Jul 2024|Jul 19, 2024/);
    await expect(search).toBeFocused();
    await expect(month).toHaveValue("all");
    await expect(page.locator(".metrics")).toHaveCount(0);
    assert.equal(parameter("in"), "all");
    assert.equal(parameter("q"), "PARCEL theo");
    for (const words of ["4,321.25", "4321.25 desk", "PAY-7712046", "2046"]) {
      await search.fill(words);
      await expect(rows, words).toHaveCount(1);
      await expect(rows.first(), words).toContainText("Parcel desk");
    }
    await rows.first().locator("td.num").click();
    const details = page.getByRole("dialog", { name: "Parcel desk" });
    await expect(details).toContainText("Ask Théo about the blue parcel");
    await expect(details).toContainText("PAY-7712046");
    await page.keyboard.press("Escape");
    record("explorer search: words, notes, references and exact amounts across every month");

    // The address holds the search; Back leaves it for the month it began in.
    await page.reload();
    await expect(rows).toHaveCount(1);
    await expect(search).toHaveValue("2046");
    await search.press("Escape");
    await expect(page.locator(".metrics")).toBeVisible();
    await expect(month).toHaveValue("2026-10");
    await expect(search).toBeFocused();
    assert.equal(parameter("in"), null);
    await search.fill("parcel");
    await expect(rows).toHaveCount(1);
    await page.goBack();
    await expect(page.locator(".metrics")).toBeVisible();
    await expect(search).toHaveValue("");

    // Limits by account and date, and the way out when they leave nothing.
    await search.fill(real.word);
    await expect(total).toBeVisible();
    if (width <= 760) await list.locator(".search-filters summary").click();
    await list.getByLabel("From", { exact: true }).fill("2024-01-01");
    await list.getByLabel("To", { exact: true }).fill("2024-01-10");
    await expect(rows).toHaveCount(10);
    const account = list.getByRole("combobox", { name: "Account", exact: true });
    await account.fill(real.account);
    await account.press("Enter");
    assert.equal(parameter("account"), real.account);
    await expect(rows).toHaveCount(10);
    await list.getByLabel("From", { exact: true }).fill("2024-01-11");
    await expect(rows).toHaveCount(0);
    await list.getByRole("button", { name: "Remove Filters" }).click();
    await expect(rows).toHaveCount(100);
    await expect(search).toHaveValue(real.word);
    record("explorer search: account and date limits, reload, Back and an empty result");

    // Choosing a month keeps the words; its empty result offers every month again.
    await month.selectOption("2024-01");
    await expect(rows).toHaveCount(31);
    await search.fill("parcel zebra");
    await expect(list.locator(".empty")).toContainText("in January 2024");
    await search.fill(real.word);
    await month.selectOption("all");
    await expect(rows).toHaveCount(100);

    // Selecting every match says how many that is while some are still to be drawn. In a month
    // with nothing recorded, the selection and the way out of it stay on screen.
    await list.getByRole("button", { name: "Select", exact: true }).click();
    const bulk = list.getByRole("group", { name: "Selected entries" }),
      matches = Number((await total.textContent()).match(/\d+/)[0]);
    assert.ok(matches > 100);
    await bulk.getByLabel(`Select all ${matches}`, { exact: true }).check();
    await expect(bulk).toContainText(`${matches} selected`);
    await bulk.getByLabel(`Select all ${matches}`, { exact: true }).uncheck();
    await rows.first().click();
    await expect(bulk).toContainText("1 selected");
    await page.evaluate(() => {
      const next = new URL(location.href);
      for (const name of ["q", "in"]) next.searchParams.delete(name);
      next.searchParams.set("month", "2023-05");
      history.pushState(null, "", next);
      dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.locator(".content")).toContainText("Nothing recorded this month yet");
    await expect(bulk).toContainText("1 selected · 1 not shown");
    await list.getByRole("button", { name: "Done", exact: true }).click();
    await expect(bulk).toHaveCount(0);
    await page.goBack();
    await expect(rows).toHaveCount(100);
    record("explorer search: select all matches by number, and an empty month keeps the selection");

    // A long result draws in parts, and returns to its place after Edit and Back.
    await list.locator('th[aria-label="Date"] button.sort-button').click();
    const target = list.locator(`[data-row-id="${real.id}"]`);
    await expect(target).toHaveCount(0);
    await expect(async () => {
      await page.evaluate(() => scrollTo(0, document.documentElement.scrollHeight));
      await expect(target).toHaveCount(1, { timeout: 250 });
    }).toPass();
    await target.scrollIntoViewIfNeeded();
    await page.waitForTimeout(100);
    const before = await page.evaluate(() => scrollY);
    assert.ok(before > 2000, "The entry is far down the results");
    await target.click();
    await page.getByRole("dialog").getByRole("button", { name: "Edit", exact: true }).click();
    await expect(page).toHaveURL(/correct=/);
    await page.goBack();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(target).toBeFocused();
    const after = await page.evaluate(() => scrollY);
    assert.ok(Math.abs(after - before) < 4, `Back returns to ${before}, not ${after}`);
    await expect(target).toBeInViewport();
    record(
      "explorer search: a long result keeps its rows and scroll position through Edit and Back",
    );

    // Opening an entry in a long account history draws only the rows that changed.
    await open(
      `account-summary/?account=${encodeURIComponent(real.account)}&period=all&sort=date-asc`,
    );
    const history = page.locator(".activity-table tbody tr");
    assert.ok((await history.count()) >= OLDER);
    const drawn = () => page.evaluate(() => window.amountsDrawn);
    let count = await drawn();
    const balances = await history.locator(".activity-balance").allTextContents();
    const second = history.nth(1).locator(".row-open");
    await second.click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.keyboard.press("ArrowDown");
    await expect(history.nth(2)).toHaveAttribute("data-selected", "true");
    await page.keyboard.press("Escape");
    await expect(history.nth(2).locator(".row-open")).toBeFocused();
    await page.keyboard.press("ArrowUp");
    await expect(second).toBeFocused();
    await expect(page.locator('.activity-table [data-row-id][tabindex="0"]')).toHaveCount(1);
    count = (await drawn()) - count;
    // Drawing every row again would format each one's change and balance.
    assert.ok(count < OLDER, `Opening and closing entries formatted ${count} amounts again`);
    assert.deepEqual(await history.locator(".activity-balance").allTextContents(), balances);
    // A changed filter still reaches every row's own link.
    await page.locator('th[aria-label="Date"] button.sort-button').click();
    await expect(history.nth(5).locator(".row-open")).not.toHaveAttribute("href", /sort=/);
    record("accounts: a long history draws again only the rows an opened entry changes");
    assert.deepEqual(failures, []);
  } finally {
    await page.close();
  }
}
