import { expectInjected422 } from "./expected-errors.mjs";
import assert from "node:assert/strict";
import { guard, gone } from "./held.mjs";

// The request has not reached the server while this gate is closed. This proves
// pending is visible before a commit exists, rather than exploiting a slow engine.
export async function holdWrite(page, pattern, { fail = false, method = "POST", name } = {}) {
  let open,
    finished,
    resolveReady,
    rejectReady,
    arrived = false,
    timer;
  const gate = new Promise((resolve) => (open = resolve)),
    ready = new Promise((resolve, reject) => {
      resolveReady = resolve;
      rejectReady = reject;
    }),
    done = new Promise((resolve) => (finished = resolve));
  let error;
  const handler = async (route) => {
    if (route.request().method() !== method) return route.fallback();
    arrived = true;
    clearTimeout(timer);
    resolveReady(route.request());
    await page.unroute(pattern, handler);
    error = await guard(route, async () => {
      await gate;
      if (fail) {
        expectInjected422(page, route.request().url());
        await route.fulfill({
          status: 422,
          contentType: "application/json",
          body: JSON.stringify({ detail: "This change could not be saved. Your words are kept." }),
        });
      } else await route.continue();
    });
    finished();
  };
  await page.route(pattern, handler);
  if (!arrived)
    timer = setTimeout(
      () =>
        rejectReady(
          new Error(
            `${name ? `${name}: ` : ""}No ${method} request to hold for ${pattern} after 30 seconds`,
          ),
        ),
      30_000,
    ).unref();
  ready.catch(() => {}); // The test may still be clicking when the deadline passes.
  return {
    ready,
    async release() {
      clearTimeout(timer);
      open();
      if (arrived) await done;
      else await page.unroute(pattern, handler);
      if (error && !gone(page, error)) throw error;
    },
  };
}

function still(before, after) {
  before.forEach((box, index) => {
    assert.ok(box && after[index]);
    for (const key of ["x", "y"])
      assert.ok(
        Math.abs(box[key] - after[index][key]) <= 2,
        `Control ${index} ${key}: ${box[key]} → ${after[index][key]}`,
      );
  });
}
export async function runImmediateActions({
  page,
  persona,
  expect,
  control,
  go,
  quiesce,
  snap = async () => {},
  record,
}) {
  await quiesce();
  await control("gate", { state: "ready" });
  await control("drafts", { persona, empty: true });
  await go("add/");
  const words = page.locator("#expense-words");
  await words.fill("Words kept while another form saves");
  // A queued second action can be started after leaving the first form.
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  let dialog = page.getByRole("dialog", { name: "Settings", exact: true }),
    name = dialog.getByLabel("Name", { exact: true });
  const original = await name.inputValue();
  await name.fill("First ordered save");
  const held = await holdWrite(page, "**/api/settings/name");
  let posted = 0;
  const track = (req) => {
    if (req.method() === "POST" && req.url().endsWith("/api/settings/name")) posted++;
  };
  page.on("request", track);
  try {
    const saveButton = dialog.locator(".dialog-footer button.primary[type=submit]"),
      feedback = dialog.locator(".action-feedback");
    await expect(saveButton).toHaveText("Save changes");
    await saveButton.click();
    await held.ready;
    await expect(feedback).toContainText("Accepted.");
    await expect(saveButton).toHaveText("Saving…");
    await expect(saveButton).toBeDisabled();
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await words.fill("Second expense while a direct save waits");
    const continueButton = page.locator(".add-savebar button");
    await expect(continueButton).toBeEnabled();
    await continueButton.click({ trial: true, timeout: 5000 });
    await snap("immediate-next-action-usable");
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    dialog = page.getByRole("dialog", { name: "Settings", exact: true });
    name = dialog.getByLabel("Name", { exact: true });
    await name.fill("Second ordered save");
    await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
    await expect(dialog.locator(".action-feedback")).toContainText(
      "Waiting for the earlier action",
    );
    assert.equal(posted, 1, "Second direct write has not overtaken the held first write");
    // The older completion must not close this newly opened dialog.
    await name.fill("Words typed after both submissions");
    await name.focus();
    const box = await name.boundingBox();
    await held.release();
    await expect(dialog.locator(".action-feedback")).toContainText("Saved.");
    await expect(name).toHaveValue("Words typed after both submissions");
    await expect(name).toBeFocused();
    still([box], [await name.boundingBox()]);
    record(
      "immediate FIFO: leave pending Settings, type, reopen and start another save; no overtaking, late close or input loss",
    );
  } finally {
    page.off("request", track);
    await held.release();
  }
  await name.fill(original);
  await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(dialog).toHaveCount(0, { timeout: 60000 });
  // Reload preserves an uncertain request and never silently submits it again.
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  dialog = page.getByRole("dialog", { name: "Settings", exact: true });
  await dialog.getByLabel("Name", { exact: true }).fill("Fictional reload recovery");
  const reloadGate = await holdWrite(page, "**/api/settings/name", { fail: true });
  try {
    await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
    await reloadGate.ready;
    page.once("dialog", (event) => event.accept());
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(words).toBeVisible();
    const shelf = page.locator(".pending-actions");
    await expect(shelf).toContainText("needs attention");
    await shelf.locator("summary").click();
    await expect(shelf).toContainText(
      /The page reloaded before the result arrived|Could not reach the live server\. Check your connection and try again\./,
    );
    await expect(words).toHaveValue("Second expense while a direct save waits");
    await snap("immediate-reload-interrupted");
    await reloadGate.release();
    await shelf.getByRole("button", { name: "Retry", exact: true }).click();
    await expect(shelf).toHaveCount(0, { timeout: 60000 });
    await expect(words).toHaveValue("Second expense while a direct save waits");
    record(
      "immediate reload: no automatic financial retry; original request and operation identity retained, explicit Retry and composer recovery",
    );
  } finally {
    await reloadGate.release();
  }
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  dialog = page.getByRole("dialog", { name: "Settings", exact: true });
  await dialog.getByLabel("Name", { exact: true }).fill(original);
  await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(dialog).toHaveCount(0, { timeout: 60000 });
  await quiesce();
  await control("drafts", { persona, empty: true });
}
