import assert from "node:assert/strict";
import { gunzipSync, gzipSync } from "node:zlib";
import { unpackDashboard } from "../../scripts/dashboard-wire.mjs";
import { hold as holdShared } from "./held.mjs";

function holdData(page, change = () => {}, previous) {
  return holdShared(page, previous ? "**/api/data/*/dashboard.json.gz" : "**/dashboard.json.gz", {
    accept: (_body, response) =>
      !previous || !response.url().includes("/api/data/" + previous + "/"),
    transform: (body) => {
      const data = unpackDashboard(JSON.parse(gunzipSync(body)));
      change(data);
      return gzipSync(JSON.stringify(data));
    },
  });
}

// The mounted page discovers a real publication through its normal health refresh.
async function holdViewPublication(
  { page, control, refresh },
  change,
  publish = () => control("data-refresh", { mode: "retry" }),
) {
  const { generation } = await control("data-refresh", { mode: "wait" });
  assert.ok(generation, "The fixture already published its initial views");
  const data = await holdData(page, change, generation);
  try {
    await publish();
    const current = await control("data-refresh", { mode: "wait" });
    assert.notEqual(current.generation, generation, "The publication creates a new generation");
    await refresh();
    await data.ready;
    return data;
  } catch (error) {
    await data.release();
    throw error;
  }
}

const renamed = (id, description) => (data) => {
  const row = data.transactions.find((t) => t.id === id || t.storeId === id);
  assert.ok(row, "The seeded entry is in the data");
  row.description = description;
};

async function initialMonthBookmark({ page, base, expect, record }) {
  for (const [path, title] of [
    ["explorer", "Explorer"],
    ["atlas", "Atlas"],
  ]) {
    const fresh = await page.context().newPage();
    const data = await holdData(fresh);
    try {
      await fresh.goto(base + path + "/?month=1900-01", { waitUntil: "domcontentloaded" });
      await data.ready;
      await expect(fresh.getByRole("heading", { level: 1, name: title })).toBeVisible();
      await data.release();
      await expect(fresh.locator(".loading-state")).toHaveCount(0);
      await expect(fresh.locator(".page-heading p")).toHaveText(
        title === "Explorer" ? /November 2026/ : /November 2026|Daily spending across/,
        { timeout: 1000 },
      );
    } finally {
      await data.release();
      await fresh.close();
    }
  }
  record("initial load: an unsupported bookmarked month falls back once the snapshot arrives");
}

async function entryNavigation({ page, expect, control, go, refresh, record }, seed) {
  for (const view of ["explorer", "journal"]) {
    await go(view + "/?month=2026-11&q=Willow+retention");
    const table = page.locator("." + view + " .data-table");
    const stop = table.locator('[data-row-id][tabindex="0"]');
    const row = (id) => table.locator(`[data-row-id="${id}"]`);
    const assertStop = async (id) => {
      await expect(stop).toHaveCount(1);
      await expect(stop).toHaveAttribute("data-row-id", id);
    };
    const tip = page.locator(".entry-text-tooltip");
    const url = page.url();
    await assertStop(seed.old);
    await row(seed.old).focus();
    await page.keyboard.press("ArrowDown");
    await expect(row(seed.shared)).toBeFocused();
    await assertStop(seed.shared);
    await expect(tip).toHaveText(await row(seed.shared).getAttribute("aria-label"));
    assert.equal(page.url(), url);
    await page.keyboard.press("Escape");
    await expect(tip).toHaveCount(0);
    await expect(row(seed.shared)).toBeFocused();

    await table.locator('th[aria-label="Description"] button.sort-button').click();
    await expect(table.locator("[data-row-id]").first()).toHaveAttribute("data-row-id", seed.plain);
    await assertStop(seed.shared);
    const search = page.locator("#" + view + "-search");
    // The first row stays mounted while the cursor row disappears and returns.
    await search.fill("Willow lunch");
    await assertStop(seed.plain);
    await search.fill("Willow retention");
    await assertStop(seed.shared);
    await row(seed.shared).focus();
    await page.keyboard.press("Enter");
    await expect(page.locator("#entry-title")).toBeFocused();
    await page.keyboard.press("ArrowDown");
    await expect(page).toHaveURL(new RegExp("entry=" + seed.old));
    await page.keyboard.press("Escape");
    await expect(row(seed.old)).toBeFocused();
    await assertStop(seed.old);
    assert.equal(new URL(page.url()).searchParams.has("entry"), false);

    const data = await holdViewPublication({ page, control, refresh }, (snapshot) => {
      snapshot.transactions = snapshot.transactions.filter((item) => item.id !== seed.shared);
    });
    try {
      await page.keyboard.press("ArrowUp");
      await expect(row(seed.shared)).toBeFocused();
      await assertStop(seed.shared);
      await data.release();
      await expect(row(seed.shared)).toHaveCount(0);
      await assertStop(seed.plain);
    } finally {
      await data.release();
    }
    record(view + ": one row Tab stop across arrows, sort, filter, inspector and data replacement");
  }
}

export async function runViewTiming({
  page,
  base,
  persona,
  expect,
  control,
  go,
  refresh,
  record,
  quiesce,
  resetDrafts,
}) {
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  await control("add-pause", { enabled: false });
  const seed = await control("retention", {});
  await initialMonthBookmark({ page, base, expect, record });

  await go("explorer/?month=2026-11");
  const search = page.locator("#explorer-search");
  await search.click();
  await page.keyboard.type("Wil");
  const data = await holdViewPublication(
    { page, control, refresh },
    renamed(seed.plain, "Willow lunch, searched"),
  );
  try {
    await expect(search).toBeFocused();
    await data.release();
    await expect(page.locator(`[data-row-id="${seed.plain}"]`)).toContainText(
      "Willow lunch, searched",
    );
    await page.keyboard.type("low");
    await expect(search).toHaveValue("Willow");
    await expect(search).toBeFocused();
  } finally {
    await data.release();
  }
  record("views timing: Explorer search keeps focus and typing through a held data reload");
  await entryNavigation({ page, expect, control, go, refresh, record }, seed);

  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
}
