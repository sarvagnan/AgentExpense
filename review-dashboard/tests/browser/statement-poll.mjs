import assert from "node:assert/strict";
import { benignConsole } from "./console-filter.mjs";
import { forward, hold, replacementHeaders, settleTasks } from "./held.mjs";
import { networkIdle, trackRequests } from "./idle.mjs";

// WebKit can report a revalidated read as 200. Check the validator the browser
// sent, then replay that exact conditional read against the server for its wire status.
async function checkRevalidation(page, current, trigger) {
  const poll = current.url();
  const next = page.waitForResponse(poll);
  await trigger();
  const response = await next;
  const validator = response.request().headers()["if-none-match"];
  assert.ok(validator);
  assert.equal(validator, current.headers().etag);
  const wire = await fetch(poll, { headers: { "If-None-Match": validator } });
  assert.equal(wire.status, 304);
  await settleTasks(page);
}

async function restoreElsewhere(context, base, id, expect) {
  const tab = await context.newPage();
  const errors = [],
    restores = [];
  tab.on("pageerror", (error) => errors.push(error.message));
  tab.on("request", (request) => {
    if (request.method() === "POST" && request.url().startsWith(base + "api/retention/operations/"))
      restores.push(request.postDataJSON().item_id);
  });
  try {
    await tab.route("**/*", (route) =>
      route.request().url().startsWith(base) ? route.continue() : route.abort("blockedbyclient"),
    );
    await tab.goto(base + "trash/?item=" + id);
    const row = tab.locator(".trash-row");
    await row.getByRole("button", { name: "Restore", exact: true }).click();
    await expect(row).toHaveCount(0, { timeout: 30000 });
    assert.deepEqual(restores, [id]);
    assert.deepEqual(errors, []);
  } finally {
    await tab.close();
  }
}

// Real list bodies, validators and Trash writes. Only transport delivery is controlled.
export async function runStatementPoll({
  page,
  base,
  stage,
  expect,
  control,
  go,
  record,
  quiesce,
}) {
  await quiesce();
  await control("reset-workflows", {});
  await control("gate", { state: "ready" });
  const poll = base + "api/statements?view=queue-v1";
  await go("queue/");
  const refresh = page.getByRole("button", { name: "Refresh", exact: true });
  const old = await hold(page, poll, {
    // Fetch a body even when Queue already has the empty list.
    transform(body) {
      assert.deepEqual(JSON.parse(body), { sessions: [] });
      return body;
    },
  });
  let id;
  try {
    await refresh.click();
    await old.ready;
    ({ id } = await control("retention-saved-statement", { locked: true }));
    const row = page.locator(`a.draft-row[href$="?session=${id}"]`);
    // A resumed document starts another poll while its keepalive read can
    // still arrive. Make the stale reply land after the new row is painted.
    const next = page.waitForResponse(poll);
    await page.evaluate(() => {
      window.dispatchEvent(new Event("pagehide"));
      window.dispatchEvent(new Event("pageshow"));
    });
    const current = await next;
    assert.equal(current.status(), 200);
    assert.equal((await current.json()).sessions[0].id, id);
    await expect(row.locator(".draft-status")).toHaveText("Question");
    const late = page.waitForResponse(poll);
    await old.release();
    assert.deepEqual(await (await late).json(), { sessions: [] });
    await settleTasks(page);
    await expect(row).toBeVisible();
    await checkRevalidation(page, current, () => refresh.click());
    await expect(row).toHaveCount(1);
    await row.click();
    await expect(page.locator(".statement-current")).toContainText("Password needed");
    record("Queue ignores a late empty poll after resume and keeps the newer ETag and detail");
  } finally {
    await old.release();
  }

  const context = page.context();
  const add = await context.newPage();
  trackRequests(add);
  const errors = [],
    writes = [],
    failed = [];
  const endpoint = base + "api/statements/" + id;
  const countWrite = (request) => {
    if (request.url() === endpoint && request.method() !== "GET") writes.push(request.method());
  };
  context.on("request", countWrite);
  add.on("pageerror", (error) => errors.push(error.message));
  add.on("requestfailed", (request) => {
    if (request.url() === poll) failed.push(request.failure().errorText);
  });
  add.on("console", (message) => {
    if (message.type() !== "error" || benignConsole(message.text())) return;
    if (
      message.location().url === poll &&
      /connection reset|ERR_CONNECTION_RESET|network connection was lost/i.test(message.text())
    )
      return;
    errors.push(message.text());
  });
  try {
    await add.route("**/*", (route) =>
      route.request().url().startsWith(base) ? route.continue() : route.abort("blockedbyclient"),
    );
    const initial = add.waitForResponse(poll);
    await add.goto(base + "add/");
    const tag = (await initial).headers().etag;
    assert.ok(tag);
    await networkIdle(add);
    const manifest = await stage.json("ledger.json");
    await add.evaluate(
      ({ key, results }) => {
        sessionStorage.setItem(key, JSON.stringify(results));
        window.dispatchEvent(new Event("add-results-changed"));
      },
      { key: "ledger-add-visit-" + manifest.id, results: [{ id, type: "statement" }] },
    );
    const result = add.locator(`[data-result-id="${id}"]`);
    await expect(result).toContainText("Needs an answer");
    // A second session makes the conditional reads return a real changed
    // representation. Neither a partial JSON body nor a reset may advance Add's ETag.
    const other = await control("add-statement-state", { state: "found" });
    const attempts = [];
    const interrupt = forward(
      add,
      async (response, route) => {
        const data = await response.body();
        assert.equal(response.status(), 200);
        assert.ok(JSON.parse(data).sessions.some((s) => s.id === other.id));
        attempts.push(route.request().headers()["if-none-match"]);
        if (attempts.length === 1) {
          await route.fulfill({
            response,
            headers: { ...replacementHeaders(response.headers()), etag: response.headers().etag },
            body: data.subarray(0, Math.floor(data.length / 2)),
          });
        } else await route.abort("connectionreset");
      },
      { failures: errors },
    );
    await add.route(poll, interrupt);
    await add.evaluate(() => window.dispatchEvent(new Event("focus")));
    const reconnect = add.getByRole("button", { name: "Check connection" });
    await expect(reconnect).toBeVisible({ timeout: 15000 });
    assert.deepEqual(attempts, [tag, tag]);
    assert.equal(failed.length, 1);
    await expect(result).toContainText("Needs an answer");
    record(
      "Add retains the previous result and validator across a truncated poll and a reset on retry",
    );

    // Keep the pre-discard result in flight while Queue commits the delete.
    const pending = await hold(page, poll, { transform: (body) => body });
    try {
      await page.evaluate(() => window.dispatchEvent(new Event("drafts-changed")));
      await pending.ready;
      const deleted = page.waitForResponse(
        (r) => r.url() === endpoint && r.request().method() === "DELETE",
      );
      await page.getByRole("button", { name: "Discard", exact: true }).click();
      assert.equal((await deleted).status(), 204);
      await expect(page.locator("#statement-discarded")).toContainText("Item moved to Trash");
      const delayed = page.waitForResponse(poll);
      await pending.release();
      assert.ok((await (await delayed).json()).sessions.some((s) => s.id === id));
      // Queue defers unrelated insertions while the pointer or focus is in
      // the detail panel. Leave it without triggering another refresh.
      await refresh.hover();
      await refresh.focus();
      await expect(page.locator(`a.draft-row[href$="?session=${other.id}"]`)).toHaveCount(1);
      await expect(page.locator(`a.draft-row[href$="?session=${id}"]`)).toHaveCount(0);
    } finally {
      await pending.release();
    }
    await add.unroute(poll, interrupt);
    // The summary no longer includes the visit result. Lose its first detail
    // response while the list and health endpoints continue to work.
    let detailReads = 0;
    await add.route(
      endpoint,
      forward(
        add,
        async (response, route) => {
          assert.ok((await response.json()).trashed_at);
          if (++detailReads === 1) {
            await route.fulfill({
              response,
              headers: replacementHeaders(response.headers()),
              body: "{",
            });
          } else await route.fulfill({ response });
        },
        { failures: errors },
      ),
    );
    const resumed = add.waitForResponse(poll);
    await reconnect.click();
    const recovered = await resumed;
    assert.equal(recovered.request().headers()["if-none-match"], tag);
    assert.deepEqual(
      (await recovered.json()).sessions.map((s) => s.id),
      [other.id],
    );
    await expect(reconnect).toHaveCount(0);
    await expect(result).toHaveCount(0, { timeout: 15000 });
    assert.equal(detailReads, 2);
    await checkRevalidation(add, recovered, () =>
      add.evaluate(() => window.dispatchEvent(new Event("focus"))),
    );
    await expect(result).toHaveCount(0);
    assert.deepEqual(writes, ["DELETE"]);
    const trash = await (await fetch(base + "api/trash")).json();
    assert.equal(trash.items.filter((item) => item.id === id).length, 1);
    assert.deepEqual(errors, []);
    record(
      "Queue discards once while Add is offline and a reconnect plus 304 cannot restore the row",
    );

    await restoreElsewhere(context, base, id, expect);
    const restored = page.locator(`a.draft-row[href$="?session=${id}"]`);
    const afterRestore = page.waitForResponse(poll);
    await refresh.click();
    await expect(restored.locator(".draft-status")).toHaveText("Saved");
    await expect(page.locator("#statement-discarded")).toHaveCount(0);
    await add.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(result.locator(".result-status")).toHaveText("Saved");
    await checkRevalidation(page, await afterRestore, () => refresh.click());
    await expect(restored).toHaveCount(1);
    assert.equal(detailReads, 2, "Restored results use the queue caption");
    assert.deepEqual(writes, ["DELETE"]);
    assert.deepEqual(errors, []);
    record(
      "A transient Add detail failure retries and another tab's Restore updates Queue and Add without reload",
    );
  } finally {
    context.off("request", countWrite);
    await add.close();
  }
  const { editing } = await control("retention-queue", { aged: true });
  await go("queue/?draft=" + editing);
  const draft = page.locator(`a.draft-row[href$="?draft=${editing}"]`);
  await expect(draft).toHaveCount(1);
  await page
    .getByRole("article", { name: "Item details" })
    .getByRole("button", { name: "Discard", exact: true })
    .click();
  const notice = page
    .locator(".drafts-page > .live-notice")
    .filter({ hasText: "Item moved to Trash" });
  await expect(notice).toBeVisible();
  await expect(draft).toHaveCount(0);
  await restoreElsewhere(context, base, editing, expect);
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(draft).toHaveCount(1);
  await expect(notice).toHaveCount(0);
  record("Focus shows a draft restored in another tab and clears its discarded notice");
  await quiesce();
  await control("reset-workflows", {});
}
