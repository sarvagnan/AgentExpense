import assert from "node:assert/strict";
import { gunzipSync, gzipSync } from "node:zlib";
import { holdResponse as hold } from "./retention-timing.mjs";
import { hold as holdShared } from "./held.mjs";
import { holdWrite as holdRequest } from "./immediate-actions.mjs";

function holdData(page, change = () => {}, previous) {
  return holdShared(page, previous ? "**/api/data/*/dashboard.json.gz" : "**/dashboard.json.gz", {
    accept: (_body, response) =>
      !previous || !response.url().includes("/api/data/" + previous + "/"),
    transform: (body) => {
      const data = JSON.parse(gunzipSync(body));
      change(data);
      return gzipSync(JSON.stringify(data));
    },
  });
}
// The mounted page discovers a real publication through its normal health refresh.
export async function holdViewPublication(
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

export async function initialLoadShell({ page, base, expect, record, entryId }) {
  const views = [
    ["", "Explorer"],
    ["explorer/?month=2026-10", "Explorer"],
    ["atlas/", "Atlas"],
    ["journal/", "Journal"],
    ["journal/?month=2026-10", "Journal"],
    ["forecast/", "Forecast"],
    ["forecast/?section=rules", "Rules"],
    ["review/", "Review"],
    ["queue/", "Queue"],
    ["queue/?correct=" + entryId, "Edit entry"],
    ["add/", "Add"],
    ["account-summary/?account=" + encodeURIComponent("Assets:Bank:Willow everyday"), "Accounts"],
  ];
  const time = new Date("2026-11-01T12:00:00Z");
  for (const [path, title] of views) {
    const fresh = await page.context().newPage();
    await fresh.clock.install({ time });
    await fresh.clock.pauseAt(new Date(+time + 1000));
    await fresh.addInitScript(() => {
      const start = performance.now();
      function frame() {
        if (document.querySelector(".content h1")?.getBoundingClientRect().height)
          window.shellFrame = performance.now() - start;
        else requestAnimationFrame(frame);
      }
      requestAnimationFrame(frame);
    });
    const data = await holdShared(fresh, "**/dashboard.json.gz", { limit: 30000 });
    try {
      await fresh.goto(base + path, { waitUntil: "domcontentloaded" });
      await data.ready;
      const heading = fresh.getByRole("heading", { level: 1, name: title, exact: true });
      const link = fresh
        .locator(".sidebar:visible, .phone-live-nav:visible")
        .getByRole("link", { name: "Add", exact: true });
      await expect(heading).toBeVisible({ timeout: 1000 });
      await expect(link).toBeVisible();
      await fresh.clock.runFor(96);
      const frame = await fresh.evaluate(() => window.shellFrame);
      assert.ok(frame <= 96, "The heading made an animation frame within 96 ms on the test clock");
      await expect(fresh.getByText("Loading ledger data…", { exact: true })).toBeVisible();
      await link.focus();
      const before = [await heading.boundingBox(), await link.boundingBox()];
      await data.release();
      await expect(fresh.getByText("Loading ledger data…", { exact: true })).toHaveCount(0);
      await expect(heading).toBeVisible({ timeout: 1000 });
      if (title === "Forecast")
        await expect(fresh.locator(".content").getByRole("heading", { level: 1 })).toHaveCount(1);
      await expect(link).toBeFocused();
      const after = [await heading.boundingBox(), await link.boundingBox()];
      for (const [index, box] of after.entries()) {
        for (const key of ["x", "y", "height"])
          assert.ok(
            Math.abs(box[key] - before[index][key]) < 1,
            `${title} ${index === 0 ? "heading" : "navigation"}: ${key} moved from ${before[index][key]} to ${box[key]}`,
          );
      }
    } finally {
      await data.release();
      await fresh.close();
    }
  }
  record("initial load: the shell and heading paint while data waits and keep their position");
}

export async function initialNavigationFocus({ page, base, expect, record, shellTab = "Tab" }) {
  if (page.viewportSize().width !== 412) return;
  const fresh = await page.context().newPage();
  const time = new Date("2026-11-01T12:00:00Z");
  await fresh.clock.install({ time });
  await fresh.clock.pauseAt(new Date(+time + 1000));
  const data = await holdShared(fresh, "**/dashboard.json.gz", { limit: 30000 });
  try {
    await fresh.goto(base + "queue/", { waitUntil: "domcontentloaded" });
    await data.ready;
    await fresh.getByRole("button", { name: "Views", exact: true }).press("Enter");
    const explorer = fresh.locator("#phone-more-views").getByRole("link", { name: "Explorer" });
    await explorer.press("Enter");
    await fresh.clock.runFor(32);
    await expect(explorer).toHaveCount(0);
    const heading = fresh.getByRole("heading", { name: "Explorer", level: 1 });
    await expect(heading).toBeFocused({ timeout: 1000 });
    const add = fresh
      .getByRole("navigation", { name: "Quick navigation" })
      .getByRole("link", { name: "Add", exact: true });
    await fresh.keyboard.press(shellTab);
    await expect(add).toBeFocused();
    await data.release();
    await expect(fresh.getByText("Loading ledger data…", { exact: true })).toHaveCount(0);
    await fresh.clock.runFor(32);
    await expect(add).toBeFocused();
  } finally {
    await data.release();
    await fresh.close();
  }
  record("initial navigation: keyboard focus follows Views and stays where the user moves it");
}

export async function initialLoadDeadline({ page, base, expect, record, snap }) {
  const fresh = await page.context().newPage();
  const time = new Date("2026-11-01T12:00:00Z");
  await fresh.clock.install({ time });
  await fresh.clock.pauseAt(new Date(+time + 1000));
  const first = await holdData(fresh);
  let second;
  try {
    await fresh.goto(base + "explorer/", { waitUntil: "domcontentloaded" });
    await first.ready;
    second = await holdData(fresh);
    const loading = fresh.locator(".loading-state");
    await fresh.clock.runFor(11999);
    await expect(loading).toContainText("Loading ledger data…");
    await fresh.clock.runFor(1);
    await expect(loading).toContainText("Trying again", { timeout: 3000 });
    await second.ready;
    await snap("initial-load-retrying", { target: fresh });
    await fresh.clock.runFor(12000);
    await expect(loading).toContainText("Ledger unavailable");
    await snap("initial-load-failed", { target: fresh });
    await first.release();
    await second.release();
    const retry = loading.getByRole("button", { name: "Retry", exact: true });
    await expect(retry).toBeEnabled();
    await fresh.clock.resume();
    await retry.click();
    await expect(fresh.locator(".content h1").first()).toBeFocused();
  } finally {
    await first.release();
    await second?.release();
    await fresh.close();
  }
  record(
    "initial load: retry at 12 seconds, fail at 24 seconds, ignore late data and keep manual Retry usable",
  );
}

export async function initialMonthBookmark({ page, base, expect, record }) {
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

export async function initialEmptyForecast({ page, base, expect, record }) {
  const fresh = await page.context().newPage();
  const data = await holdData(fresh, (snapshot) => {
    snapshot.months = [];
    snapshot.forecasts = [];
  });
  try {
    await fresh.goto(base + "forecast/", { waitUntil: "domcontentloaded" });
    await data.ready;
    const heading = fresh.getByRole("heading", { level: 1, name: "Forecast", exact: true });
    const overview = fresh.getByRole("button", { name: "Overview", exact: true });
    await expect(heading).toBeVisible();
    const before = await heading.boundingBox();
    await overview.focus();
    await data.release();
    await expect(fresh.getByText("No expenses yet.", { exact: true })).toBeVisible();
    const after = await heading.boundingBox();
    assert.ok(
      Math.abs(after.y - before.y) < 1,
      `Empty Forecast heading moved from ${before.y} to ${after.y}`,
    );
    await expect(overview).toBeFocused({ timeout: 1000 });
  } finally {
    await data.release();
    await fresh.close();
  }
  record("initial load: empty Forecast keeps its heading position and section focus");
}

export async function initialAssets({ page, base, expect, record }) {
  const fresh = await page.context().newPage(),
    assets = new Set();
  const entry = await holdShared(fresh, "**/assets/index-*.js");
  const dashboard = await holdShared(fresh, "**/assets/dashboard-*.js");
  fresh.on("request", (request) => {
    const match = request.url().match(/\/assets\/dashboard-[^/]+\.(js|css)$/);
    if (match) assets.add(match[1]);
  });
  try {
    await fresh.goto(base + "review/", { waitUntil: "commit" });
    await entry.ready;
    await expect.poll(() => [...assets].sort(), { timeout: 1000 }).toEqual(["css", "js"]);
    await entry.release();
    await dashboard.ready;
    await expect(fresh.locator("main.loading-state")).toContainText("Loading ledger data…");
    await dashboard.release();
    await expect(fresh.getByRole("heading", { name: "Review", level: 1 })).toBeVisible();
  } finally {
    await entry.release();
    await dashboard.release();
    await fresh.close();
  }
  record("initial load: Dashboard assets start in parallel and the entry paints a loader");
}

export async function initialAssetRetry({ page, base, expect, record }) {
  for (const suffix of ["js", "css"]) {
    const broken = await page.context().newPage();
    const pattern = "**/assets/dashboard-*." + suffix;
    let refetch;
    await broken.route(pattern, (route) => route.abort());
    try {
      await broken.goto(base + "review/", { waitUntil: "domcontentloaded" });
      await expect(broken.getByRole("heading", { name: "Ledger unavailable" })).toBeVisible({
        timeout: 2000,
      });
      await broken.unroute(pattern);
      refetch = await holdRequest(broken, pattern, { method: "GET" });
      const retry = broken.getByRole("button", { name: "Retry", exact: true });
      await retry.press("Enter");
      await expect(broken.locator('main.loading-state[aria-busy="true"]')).toContainText(
        "Loading ledger data…",
        { timeout: 100 },
      );
      await refetch.ready;
      await expect(retry).toHaveCount(0);
      await refetch.release();
      await expect(broken.getByRole("heading", { name: "Review", level: 1 })).toBeVisible();
      await expect(broken.locator(".loading-state")).toHaveCount(0);
    } finally {
      await refetch?.release();
      await broken.close();
    }
  }
  record("initial load: Retry shows loading within 100 ms and recovers both Dashboard assets");
}

export async function initialRetryFocus({ page, base, expect, record }) {
  const fresh = await page.context().newPage();
  try {
    await fresh.route(
      "**/dashboard.json.gz",
      (route) => route.fulfill({ body: "not ledger data" }),
      {
        times: 1,
      },
    );
    await fresh.goto(base + "explorer/");
    const retry = fresh.getByRole("button", { name: "Retry", exact: true });
    await expect(retry).toBeVisible();
    const data = await holdData(fresh);
    try {
      await retry.click();
      await data.ready;
      const add = fresh
        .locator(".sidebar:visible, .phone-live-nav:visible")
        .getByRole("link", { name: "Add", exact: true });
      await add.focus();
      await data.release();
      await expect(fresh.locator(".loading-state")).toHaveCount(0);
      await expect(fresh.getByText("Ledger loaded.", { exact: true })).toHaveCount(1);
      await expect(add).toBeFocused({ timeout: 1000 });
    } finally {
      await data.release();
    }
  } finally {
    await fresh.close();
  }
  record("initial load: a manual Retry preserves focus moved while data is held");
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
  shellTab,
  snap = async () => {},
}) {
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  await control("add-pause", { enabled: false });
  const seed = await control("retention", {});
  await initialLoadShell({ page, base, expect, record, entryId: seed.plain });
  await initialNavigationFocus({ page, base, expect, record, shellTab });
  await initialLoadDeadline({ page, base, expect, record, snap });
  await initialMonthBookmark({ page, base, expect, record });
  await initialEmptyForecast({ page, base, expect, record });
  await initialAssets({ page, base, expect, record });
  await initialAssetRetry({ page, base, expect, record });
  await initialRetryFocus({ page, base, expect, record });
  // App shell: the first data read is unreadable; Retry's read is held, then lands.
  const dataUrl = "**/dashboard.json.gz";
  let unreadable = true;
  const broken = async (route) => {
    if (!unreadable) return route.fallback();
    unreadable = false;
    await route.fulfill({ status: 200, contentType: "application/gzip", body: "not ledger data" });
  };
  await page.route(dataUrl, broken);
  try {
    await page.goto(base + "explorer/");
    const failure = page.locator(".load-failure");
    await expect(failure).toContainText("Ledger unavailable");
    const retry = failure.getByRole("button", { name: "Retry", exact: true }),
      held = await holdData(page);
    await retry.click();
    await held.ready;
    await expect(page.locator(".loading-state")).toContainText("Loading ledger data…");
    await expect(retry).toHaveCount(0);
    await held.release();
    await expect(page.locator(".loading-state")).toHaveCount(0);
    await expect(page.locator(".content h1").first()).toBeFocused();
  } finally {
    await page.unroute(dataUrl, broken);
  }
  record(
    "views timing: a held Retry after an unreadable first load lands once and focuses the view",
  );
  const reloadHeld = (change) => holdViewPublication({ page, control, refresh }, change);

  await go("explorer/?month=2026-11&entry=" + seed.plain);
  const inspector = page.locator("#transaction-inspector"),
    edit = inspector.getByRole("button", { name: "Edit", exact: true }),
    title = inspector.locator("#entry-title");
  await expect(edit).toBeVisible();
  await page.evaluate(() => {
    const w = window;
    w.__editMissing = 0;
    w.__inspector = document.querySelector("#transaction-inspector");
    new MutationObserver(() => {
      if (
        ![...document.querySelectorAll("#transaction-inspector button")].some(
          (b) => b.textContent === "Edit",
        )
      )
        w.__editMissing++;
    }).observe(document.body, { subtree: true, childList: true });
  });
  let data = await reloadHeld(renamed(seed.plain, "Willow lunch, reloaded"));
  try {
    await edit.focus();
    await edit.hover();
    const box = await edit.boundingBox();
    await data.release();
    await expect(title).toHaveText("Willow lunch, reloaded");
    await expect(edit).toBeFocused();
    const next = await edit.boundingBox();
    for (const key of ["x", "y", "width", "height"])
      assert.ok(Math.abs(next[key] - box[key]) < 1, `Edit moved during the reload (${key})`);
    assert.deepEqual(
      await page.evaluate(() => ({
        same: window.__inspector === document.querySelector("#transaction-inspector"),
        missing: window.__editMissing,
      })),
      { same: true, missing: 0 },
      "The open inspector and its Edit button stay through a data reload",
    );
  } finally {
    await data.release();
  }
  record("views timing: a held data reload keeps the open inspector, its Edit target and focus");

  await page.keyboard.press("Escape");
  await expect(inspector).toHaveCount(0);
  const search = page.locator("#explorer-search");
  await search.click();
  await page.keyboard.type("Wil");
  data = await reloadHeld(renamed(seed.plain, "Willow lunch, searched"));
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

  data = await reloadHeld(renamed(seed.plain, "Willow lunch, navigated"));
  try {
    // Back and forward during the reload: the newer view keeps its place and focus.
    await page.evaluate(
      (path) => {
        history.pushState({}, "", path);
        dispatchEvent(new PopStateEvent("popstate"));
      },
      new URL(base).pathname + "journal/?month=2026-11",
    );
    const heading = page.locator(".content h1").first();
    await expect(heading).toHaveText(/Journal/);
    await expect(heading).toBeFocused();
    await data.release();
    await expect(page.locator(".content")).toContainText("Willow lunch, navigated");
    await expect(heading).toBeFocused();
    assert.ok(page.url().includes("/journal/"));
  } finally {
    await data.release();
  }
  record("views timing: navigating during a held data reload keeps the new view and its focus");

  await go("account-summary/?account=" + encodeURIComponent("Assets:Bank:Willow everyday"));
  await page.getByRole("button", { name: "Account details", exact: true }).click();
  const details = page.getByRole("dialog", { name: "Account details", exact: true }),
    done = details.getByRole("button", { name: "Done", exact: true });
  await expect(done).toBeVisible();
  await done.focus();
  data = await reloadHeld(renamed(seed.plain, "Willow lunch, in Accounts"));
  try {
    await data.release();
    await expect(page.locator(".accounts-container")).toContainText("Willow lunch, in Accounts");
    await expect(details).toBeVisible();
    await expect(done).toBeFocused();
  } finally {
    await data.release();
  }
  await done.click();
  await expect(details).toHaveCount(0);
  record("views timing: Account details stays open and focused through a data reload");

  // Settings saves the name while an older read is still held: the screen must end on the saved name.
  await go("explorer/");
  const identity = page.locator(".identity:visible"),
    settings = page.getByRole("dialog", { name: "Settings", exact: true }),
    name = settings.getByLabel("Name", { exact: true });
  await identity.click();
  await expect(name).toBeFocused();
  const original = await name.inputValue();
  await settings.getByRole("button", { name: "Cancel", exact: true }).click();
  data = await reloadHeld();
  try {
    await identity.click();
    await name.fill(original + " Timing");
    const saved = page.waitForResponse(
      (r) => r.url() === base + "api/settings/name" && r.request().method() === "POST",
      { timeout: 120000 },
    );
    await settings.getByRole("button", { name: "Save changes", exact: true }).click();
    assert.equal((await saved).status(), 200);
    await data.release();
    await expect(settings).toHaveCount(0, { timeout: 120000 });
    await expect(identity).toBeFocused();
    await expect(identity).toContainText(original + " Timing");
    await expect(identity).toBeFocused();
  } finally {
    await data.release();
  }
  await identity.click();
  await name.fill(original);
  await settings.getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(settings).toHaveCount(0, { timeout: 120000 });
  await expect(identity).toContainText(original);
  record("views timing: a Settings save during a held older read ends on the saved name");
  // The agent's status arrives from the first Queue poll while Settings is already open
  // (?settings=1 opens it with the page). Nothing below the pointer may move when it lands.
  const status = await hold(page, base + "api/agent-status");
  try {
    await page.goto(base + "explorer/?settings=1");
    await page.locator(".content h1").first().waitFor();
    await status.ready;
    await expect(settings).toContainText("Checking the agent…");
    const appearance = settings.locator(".appearance");
    await appearance.scrollIntoViewIfNeeded();
    await appearance.hover();
    const box = await appearance.boundingBox();
    await status.release();
    await expect(settings.locator(".agent-ready")).toBeVisible();
    await expect(appearance).toBeEnabled();
    const next = await appearance.boundingBox();
    for (const key of ["x", "y", "width", "height"])
      assert.ok(
        Math.abs(next[key] - box[key]) < 1,
        `Settings moved under the pointer when the agent status arrived (${key})`,
      );
    await settings.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(settings).toHaveCount(0);
  } finally {
    await status.release();
  }
  record(
    "views timing: the agent status arriving in open Settings moves nothing under the pointer",
  );
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
}
