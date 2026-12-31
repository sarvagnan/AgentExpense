import { apiGet } from "./idle.mjs";
import { openPanel } from "./settings.mjs";
import assert from "node:assert/strict";
import { guard, hold } from "./held.mjs";

export async function runRetention({
  page,
  base,
  persona,
  expect,
  control,
  go,
  overflow,
  snap,
  record,
  quiesce,
  resetDrafts,
}) {
  const get = apiGet(base);
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  const seed = await control("retention", {});
  await go("add/?draft=" + seed.added);
  const added = page.locator(".just-added-row").filter({ hasText: "Willow lunch" });
  await expect(added).toBeVisible();
  await snap("retention-just-added");
  await added.getByRole("link", { name: "Open entry", exact: true }).click();
  const inspector = page.locator("#transaction-inspector");
  await expect(inspector).toBeVisible();
  await expect(inspector.getByRole("button", { name: "Edit", exact: true })).toBeVisible();
  await expect(inspector.getByRole("button", { name: "Delete", exact: true })).toBeVisible();
  assert.equal(await inspector.locator("button").first().innerText(), "Edit");
  await snap("retention-inspector");
  await inspector.getByRole("button", { name: "Delete", exact: true }).click();
  let dialog = page.getByRole("dialog", { name: "Move this entry to Trash?", exact: true });
  await expect(dialog).toContainText("Willow-only.txt");
  await expect(dialog).toContainText("Willow-shared.txt");
  await expect(dialog).toContainText("cited by 1");
  await dialog.getByLabel("Reason (optional)").fill("Fictional duplicate");
  // the file lists are labelled groups under the dialog's title, never larger than it, with no gap of their own above the list.
  const sizes = await dialog.evaluate((node) => {
    const title = node.querySelector("#delete-entry-title"),
      heads = [...node.querySelectorAll(".retention-files h3")],
      list = node.querySelector(".retention-files ul");
    return {
      title: parseFloat(getComputedStyle(title).fontSize),
      heads: heads.map((h) => parseFloat(getComputedStyle(h).fontSize)),
      gap: list.getBoundingClientRect().top - heads[0].getBoundingClientRect().bottom,
    };
  });
  assert.equal(sizes.heads.length, 2);
  assert.ok(
    sizes.heads.every((size) => size < sizes.title),
    `File headings are smaller than the title (${JSON.stringify(sizes)})`,
  );
  assert.ok(sizes.gap <= 6, `The list follows its label closely (${sizes.gap})`);
  await overflow("Delete confirmation");
  await snap("retention-delete-dialog");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(inspector).toBeVisible();
  await inspector.getByRole("button", { name: "Delete", exact: true }).click();
  dialog = page.getByRole("dialog", { name: "Move this entry to Trash?", exact: true });
  await dialog.getByRole("button", { name: "Move to Trash", exact: true }).click();
  await expect(page.locator(".retention-notice")).toContainText("Willow lunch moved to Trash", {
    timeout: 180000,
  });
  await expect(page.locator(".just-added-row")).toHaveCount(0);
  // The notice sits in the content column under the page heading, not above the app's top bar.
  {
    const [heading, notice] = await Promise.all([
      page.locator(".content h1").first().boundingBox(),
      page.locator(".retention-notice").boundingBox(),
    ]);
    assert.ok(
      notice.y >= heading.y + heading.height,
      `Deleted notice must sit below the H1: ${JSON.stringify({ heading, notice })}`,
    );
  }
  await snap("retention-deleted-notice");
  await page
    .locator(".retention-notice")
    .getByRole("link", { name: "Open Trash", exact: true })
    .click();
  await expect(page.getByRole("heading", { name: "Trash", exact: true })).toBeVisible();
  await expect(page.locator(".trash-row")).toHaveCount(1);
  await expect(page.locator(".retention-notice")).toHaveCount(0);
  await expect(page.locator(".trash-row[data-selected=true]")).toContainText("Willow lunch");
  await snap("retention-trash");
  // Nothing has failed, so no empty message rows hold the list away from the heading.
  {
    const [heading, list] = await Promise.all([
      page.locator(".page-header").boundingBox(),
      page.locator(".trash-list").boundingBox(),
    ]);
    assert.ok(
      list.y - heading.y - heading.height <= 40,
      `Trash starts under its heading: ${JSON.stringify({ heading, list })}`,
    );
  }
  await page.locator(".trash-row").getByRole("button", { name: "Restore", exact: true }).click();
  await expect(page.locator(".trash-row")).toHaveCount(0, { timeout: 180000 });
  await go("explorer/?month=2026-11&entry=" + seed.plain);
  await expect(inspector).toContainText("Willow lunch");
  await expect(inspector.getByRole("button", { name: "Delete", exact: true })).toBeVisible();
  await inspector.getByRole("button", { name: "Close details" }).click();
  record("6f C Just added inspector, first Edit action, Delete confirmation, exact Trash restore");
  for (const [name, id, text] of [
    ["clock", seed.old, "Delete window"],
    ["bank", seed.bank, "confirmed balance"],
    ["card", seed.card, "filed statement"],
  ]) {
    await go("explorer/?month=" + (name === "clock" ? "2026-11" : "2026-10") + "&entry=" + id);
    await expect(inspector.locator(".retention-control")).toContainText(text);
    await expect(inspector.getByRole("button", { name: "Delete", exact: true })).toHaveCount(0);
    await inspector.locator(".retention-control").scrollIntoViewIfNeeded();
    // the lock icon has its own column; the reason's wrapped lines start beside it, never under it.
    const lock = await inspector.locator(".retention-lock").evaluate((node) => {
      const icon = node.querySelector(".icon").getBoundingClientRect(),
        text = node.querySelector("span").getBoundingClientRect();
      return { gap: text.left - icon.right, lines: text.height };
    });
    assert.ok(lock.gap >= 4, `The lock line keeps a gap after its icon (${JSON.stringify(lock)})`);
    await snap("retention-lock-" + name);
    await inspector.getByRole("button", { name: "Close details" }).click();
  }
  assert.ok(
    seed.unknown && seed.unknown_month,
    "The fixture must include an entry from the first commit",
  );
  await go("explorer/?month=" + seed.unknown_month + "&entry=" + seed.unknown);
  await expect(inspector.locator(".retention-control")).toContainText("first ledger commit");
  await expect(inspector.getByRole("button", { name: "Delete", exact: true })).toHaveCount(0);
  await inspector.locator(".retention-control").scrollIntoViewIfNeeded();
  await snap("retention-lock-first-commit");
  await inspector.getByRole("button", { name: "Close details" }).click();
  record("6f C card membership, bank balance and time-window Delete locks");
  await go("explorer/?month=2026-11&q=willow&entry=" + seed.plain);
  const rows = await page.locator(".entries-panel tbody tr").allTextContents();
  const lunch = rows.findIndex((row) => row.includes("Willow lunch"));
  const market = rows.findIndex((row) => row.includes("Willow market"));
  assert.ok(lunch >= 0 && market >= 0 && Math.abs(lunch - market) === 1);
  const step = (forward) =>
    inspector
      .getByRole("button", {
        name: market > lunch === forward ? "Next entry" : "Previous entry",
      })
      .click();
  const startDelete = () => inspector.getByRole("button", { name: "Delete", exact: true }).click();
  const reason = dialog.getByLabel("Reason (optional)");
  const cancel = dialog.getByRole("button", { name: "Cancel", exact: true });
  await startDelete();
  await reason.fill("Fictional duplicate lunch");
  await cancel.click();
  await step(true);
  await expect(inspector.locator("#entry-title")).toHaveText("Willow market");
  await startDelete();
  await expect(reason).toHaveValue("");
  await cancel.click();
  await step(false);

  const operation = /\/api\/retention\/operations\/[0-9a-f]+$/;
  let body, release, work;
  const held = new Promise((resolve) => (release = resolve));
  const waitForStep = async (route) => {
    body = route.request().postDataJSON();
    work = guard(route, async () => {
      await held;
      await route.continue();
    });
    await work;
  };
  await page.route(operation, waitForStep, { times: 1 });
  try {
    await startDelete();
    await reason.fill("Fictional duplicate lunch");
    await dialog.getByRole("button", { name: "Move to Trash", exact: true }).click();
    await expect.poll(() => body?.entry_id).toBe(seed.plain);
    assert.equal(body.reason, "Fictional duplicate lunch");
    await cancel.click();
    await step(true);
    await expect(inspector.locator("#entry-title")).toHaveText("Willow market");
    release();
    const error = await work;
    if (error) throw error;
    await expect(page.locator(".retention-notice")).toContainText("Willow lunch moved to Trash", {
      timeout: 180000,
    });
    await expect(inspector.locator("#entry-title")).toHaveText("Willow market");
    await expect(inspector.getByRole("button", { name: "Delete", exact: true })).toBeEnabled();
  } finally {
    release();
    await page.unroute(operation, waitForStep);
  }
  record("retention: stepping clears the reason and a running delete stays with its entry");
  await go("trash/");
  await control("retention-confirm", {});
  await page.locator(".trash-row").getByRole("button", { name: "Restore", exact: true }).click();
  await expect(page.locator(".trash-row .trash-refusal")).toContainText("Restore refused", {
    timeout: 180000,
  });
  await expect(
    page.locator(".trash-row").getByRole("button", { name: "Restore", exact: true }),
  ).toBeEnabled();
  await snap("retention-restore-refused");
  record("6f C restore refused after a newly confirmed bank balance, with retained Trash item");
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("retention", {});

  await control("add-pause", { enabled: true });
  const queue = await control("retention-queue", {});
  await go("queue/");
  await expect(page.getByRole("heading", { name: "Queue", exact: true })).toBeVisible();
  assert.ok(page.url().includes("/queue/"));
  const headings = await page.locator(".queue-heading strong").allTextContents();
  assert.deepEqual(headings, ["Needs you", "In progress", "Saved for later"]);
  const tags = page.locator(".queue-table .draft-status");
  assert.deepEqual(await tags.allTextContents(), [
    "Question",
    "Reading",
    "Next",
    "2nd",
    "3rd",
    "Saved",
  ]);
  await expect(page.locator(".queue-heading").first()).toContainText("1 item");
  await expect(page.locator(".queue-heading").first()).not.toContainText("—");
  await overflow("Queue");
  await snap("retention-queue");
  await page.locator(".draft-row").filter({ hasText: "Willow question" }).click();
  await expect(page.getByRole("article", { name: "Item details" })).toContainText("Which account");
  await expect(page.getByRole("article", { name: "Item details" })).toContainText("Understood as");
  const shownDate = await page.evaluate(
    (locale) =>
      new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", year: "numeric" }).format(
        new Date(2026, 10, 2, 12),
      ),
    { asha: "en-IN", empty: "en-US", jordan: "en-US", sam: "en-GB" }[persona],
  );
  await expect(
    page.locator(".queue-pieces .sentence-piece").filter({ hasText: /^Date/ }),
  ).toHaveText(new RegExp(`^Date · .*${shownDate.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}$`));
  await expect(page.locator(".queue-pieces")).not.toContainText("2026-11-02");
  // Chips read as words: no account paths, and "Missing" once at most. A file row keeps its name on one line, even on a phone.
  await expect(page.locator(".queue-pieces")).not.toContainText(
    /\b(?:Assets|Liabilities|Expenses):/,
  );
  assert.ok(
    (await page.locator(".queue-pieces").innerText()).split("Missing").length <= 2,
    "Missing appears once at most",
  );
  for (const row of await page.locator(".draft-detail .attachments li").all()) {
    const box = await row.boundingBox(),
      name = await row.locator(".attachment-file").evaluate((n) => ({
        height: n.getBoundingClientRect().height,
        line: parseFloat(getComputedStyle(n).lineHeight) || 20,
        overflow: getComputedStyle(n).textOverflow,
      }));
    assert.ok(box.height <= 96, `File row stays compact: ${box.height}`);
    assert.ok(
      name.height <= name.line * 1.5,
      `File name stays on one line: ${JSON.stringify(name)}`,
    );
    assert.equal(name.overflow, "ellipsis");
  }
  await snap("retention-queue-question");
  await go("queue/?draft=" + queue.editing);
  const detail = page.getByRole("article", { name: "Item details" });
  await expect(detail.getByRole("button", { name: "Send to the agent" })).toBeVisible();
  await detail
    .getByRole("textbox", { name: "Your words", exact: true })
    .fill("Willow saved words edited 26");
  await snap("retention-queue-saved");
  await detail.getByRole("button", { name: "Discard", exact: true }).click();
  await expect(
    page.locator(".drafts-page > .live-notice").filter({ hasText: "Item moved to Trash." }),
  ).toBeVisible({ timeout: 180000 });
  await go("trash/?item=" + queue.editing);
  await expect(page.locator(".trash-row")).toContainText("Willow saved words edited 26");
  await snap("retention-queue-trash");
  await page.locator(".trash-row").getByRole("button", { name: "Restore", exact: true }).click();
  await expect(page.locator(".trash-row")).toHaveCount(0, { timeout: 180000 });
  await go("queue/?draft=" + queue.editing);
  await expect(detail.getByRole("textbox", { name: "Your words", exact: true })).toHaveValue(
    "Willow saved words edited 26",
  );
  assert.equal((await get("drafts/" + queue.editing)).state, "editing");
  for (const [state, text] of [
    ["working", "The agent is reading this item"],
    ["queued", "This item is waiting for the agent to start"],
  ]) {
    await go("queue/?draft=" + queue[state]);
    await expect(detail).toContainText(text);
    await snap("retention-queue-" + state);
  }
  const failed = await control("retention-queue", { failed: true });
  await go("queue/?draft=" + failed.failed);
  await expect(detail).toContainText("The agent couldn’t finish this item.");
  await expect(detail.getByRole("button", { name: "Retry", exact: true })).toBeVisible();
  await snap("retention-queue-failed");
  record(
    "6f C Queue section order, tags, totals, saved words, Discard and Restore without requeue",
  );
  await quiesce();
  await resetDrafts({ persona, empty: true });
  await control("add-pause", { enabled: false });
  const aged = await control("retention-queue", { aged: true });
  // Saving the new time limit needs a separate confirmation for the affected item.
  await go("explorer/");
  await openPanel(page, "retention");
  const settings = page.getByRole("dialog", { name: "Settings", exact: true });
  await expect(settings.getByLabel("Delete an entry", { exact: true })).toBeEnabled();
  await settings.getByLabel("Delete an entry", { exact: true }).selectOption("14");
  await settings.getByLabel("Keep in Trash", { exact: true }).selectOption("3");
  await settings.getByLabel("Keep saved for later", { exact: true }).selectOption("12");
  await expect(settings).toContainText(/older (entry becomes|entries become) deletable again/);
  await expect(settings.getByRole("button", { name: "Save changes", exact: true })).toBeEnabled();
  await expect(settings.locator(".limit-effect")).toHaveCount(3);
  await expect(settings.getByText("Checking effects…")).toHaveCount(0);
  // each effect sentence takes one line on a phone, so the three limits stay evenly spaced.
  for (const effect of await settings.locator(".limit-effect > p").all()) {
    const lines = await effect.evaluate((node) =>
      Math.round(
        node.getBoundingClientRect().height / parseFloat(getComputedStyle(node).lineHeight),
      ),
    );
    assert.equal(lines, 1, `One line: ${await effect.textContent()}`);
  }
  await page.mouse.move(1, 1);
  await overflow("Time limits");
  await snap("retention-settings-preview");
  await settings.getByRole("button", { name: "Save changes", exact: true }).click();
  await expect(settings).toContainText("Remove 1 item now?");
  assert.equal((await get("settings/retention")).saved_hours, 24);
  assert.ok(!(await get("drafts/" + aged.editing)).trashed_at);
  await settings.getByRole("button", { name: "Back", exact: true }).click();
  await expect(settings.getByText("Remove 1 item now?", { exact: true })).toHaveCount(0);
  assert.equal((await get("settings/retention")).saved_hours, 24);
  await settings.getByRole("button", { name: "Save changes", exact: true }).click();
  await snap("retention-settings-confirmation");
  await settings.getByRole("button", { name: "Confirm changes", exact: true }).click();
  await expect(settings).toHaveCount(0, { timeout: 180000 });
  assert.deepEqual(await get("settings/retention"), {
    delete_days: 14,
    trash_days: 3,
    saved_hours: 12,
  });
  assert.ok((await get("drafts/" + aged.editing)).trashed_at);
  assert.ok((await get("trash")).items.some((item) => item.id === aged.editing));
  assert.equal(
    (
      await fetch(base + "api/retention/operations/" + crypto.randomUUID().replaceAll("-", ""), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "remove", items: [aged.editing] }),
      })
    ).status,
    200,
  );
  record("6f C shared time limits preview and verified immediate save");
  await go("explorer/?month=2026-11&entry=" + seed.old);
  await expect(inspector.getByRole("button", { name: "Delete", exact: true })).toBeVisible();
  await inspector.getByRole("button", { name: "Delete", exact: true }).click();
  await page
    .getByRole("dialog", { name: "Move this entry to Trash?", exact: true })
    .getByRole("button", { name: "Move to Trash", exact: true })
    .click();
  await expect(page.locator(".retention-notice")).toContainText("moved to Trash", {
    timeout: 180000,
  });
  await go("trash/");
  await page.locator(".trash-row").getByRole("button", { name: "Delete now", exact: true }).click();
  let removal = page.getByRole("dialog", { name: "Delete this item for good?", exact: true });
  await expect(removal).toContainText("version history");
  await expect(removal).toContainText("Willow-older.txt");
  await snap("retention-delete-now-dialog");
  await removal.getByRole("button", { name: "Delete now", exact: true }).click();
  await expect(page.locator(".trash-row")).toHaveCount(0, { timeout: 180000 });
  await expect(
    page.locator(".trash-result-row").getByRole("button", { name: "Removed", exact: true }),
  ).toBeDisabled();
  await expect(page.locator(".trash-result-row")).toContainText("Removed for good.");
  await expect(page.getByRole("button", { name: "Empty Trash", exact: true })).toBeDisabled();
  assert.equal((await get("trash")).items.length, 0);
  await go("explorer/?month=2026-11&entry=" + seed.plain);
  await inspector.getByRole("button", { name: "Delete", exact: true }).click();
  await page
    .getByRole("dialog", { name: "Move this entry to Trash?", exact: true })
    .getByRole("button", { name: "Move to Trash", exact: true })
    .click();
  await expect(page.locator(".retention-notice")).toContainText("moved to Trash", {
    timeout: 180000,
  });
  await go("trash/");
  await page.getByRole("button", { name: "Empty Trash", exact: true }).click();
  removal = page.getByRole("dialog", { name: "Empty Trash?", exact: true });
  await expect(removal).toContainText("Willow-only.txt");
  await snap("retention-empty-dialog");
  await removal.getByRole("button", { name: "Empty Trash", exact: true }).click();
  await expect(page.locator(".trash-row")).toHaveCount(0, { timeout: 180000 });
  await expect(
    page.locator(".trash-result-row").getByRole("button", { name: "Removed", exact: true }),
  ).toBeDisabled();
  await expect(page.locator(".trash-result-row")).toContainText("Removed for good.");
  await expect(page.getByRole("button", { name: "Empty Trash", exact: true })).toBeDisabled();
  assert.equal((await get("trash")).items.length, 0);
  await snap("retention-trash-empty");
  record("6f C Delete now and Empty Trash confirmations and permanent removal");
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  const savedStatement = await control("retention-saved-statement", {});
  await go("queue/?session=" + savedStatement.id);
  const savedRow = page.locator(".draft-row").filter({ hasText: "Willow-saved-statement.pdf" });
  await expect(savedRow.locator(".draft-status")).toHaveText("Saved");
  const statementPoll = await hold(
    page,
    (url) => url.origin + url.pathname === base + "api/statements",
    { method: "GET", count: 2 },
  );
  try {
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await statementPoll.ready;
    const discardStatement = page.getByRole("button", { name: "Discard", exact: true });
    await discardStatement.hover();
    const before = await discardStatement.boundingBox();
    await expect(discardStatement).toBeEnabled();
    assert.ok(before);
    const removed = page.waitForResponse(
      (r) =>
        r.url() === base + "api/statements/" + savedStatement.id &&
        r.request().method() === "DELETE",
    );
    await discardStatement.click();
    await statementPoll.release();
    await removed;
    await expect(
      page.getByRole("region", { name: "Statement details", exact: true }).getByRole("alert"),
    ).toHaveCount(0);
    await expect(savedRow).toHaveCount(0);
  } finally {
    await statementPoll.release();
  }
  await go("trash/");
  await expect(page.locator(".trash-row")).toContainText("Willow-saved-statement.pdf");
  await page.locator(".trash-row").getByRole("button", { name: "Restore", exact: true }).click();
  await expect(page.locator(".trash-row")).toHaveCount(0, { timeout: 180000 });
  await go("queue/?session=" + savedStatement.id);
  await expect(savedRow.locator(".draft-status")).toHaveText("Saved");
  await expect(page.getByRole("button", { name: "Send to the agent", exact: true })).toBeEnabled();
  await expect(page.locator(".statement-saved .attachment-file")).toHaveText(
    "Willow-saved-statement.pdf",
  );
  // an unread statement says so, and Discard comes before the primary, as in the fixed footers.
  await expect(page.locator("#statement-heading")).toHaveText("Statement · not read yet");
  assert.deepEqual(await page.locator(".statement-actions .button").allTextContents(), [
    "Discard",
    "Send to the agent",
  ]);
  await snap("retention-statement-saved");
  assert.equal((await get("statements/" + savedStatement.id)).state, "saved");
  record("6f C discarded statements restore as Saved without restarting their reader");
  await quiesce();
}
