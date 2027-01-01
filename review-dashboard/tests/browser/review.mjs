import {
  checkUnsettledText,
  chooseAccount,
  createAccount,
  typeFullPath,
} from "./account-picker.mjs";
import { consumeInjected422, expectInjectedHttp } from "./expected-errors.mjs";
import { benignConsole } from "./console-filter.mjs";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { forward, hold, settleTasks } from "./held.mjs";
import { networkIdle } from "./idle.mjs";

export async function runReview({
  browser,
  page,
  base,
  persona,
  engine,
  theme,
  width,
  height,
  stage,
  expect,
  control,
  go,
  overflow,
  snap,
  record,
  quiesce,
}) {
  const get = async () => {
    const r = await fetch(base + "api/review/details");
    assert.ok(r.ok, await r.clone().text());
    return r.json();
  };
  const reset = async () => {
    await quiesce();
    await control("reset-review", {});
    await go("review/");
    await expect(page.locator(".server-review-content")).toBeVisible();
  };
  const waitCount = async (count) => {
    await expect.poll(async () => (await get()).count, { timeout: 180000 }).toBe(count);
    await expect(page.locator(".review-count")).toContainText(`${count} waiting`);
  };
  const act = async (button) => {
    const [response] = await Promise.all([
      page.waitForResponse(
        (r) => r.url() === base + "api/review/actions" && r.request().method() === "POST",
        { timeout: 180000 },
      ),
      button.click(),
    ]);
    assert.ok(response.ok(), await response.text());
  };
  await reset();
  let state = await get();
  assert.equal(state.count, persona === "asha" ? 24 : persona === "jordan" ? 2 : 0);
  assert.equal(state.important, persona === "asha" ? 3 : 0);
  const nav = page
    .locator(width > 760 ? ".sidebar nav" : ".phone-live-nav")
    .locator('a[href$="review/"]');
  if (state.count) {
    await expect(nav.locator(".nav-count")).toContainText(String(state.count));
    await expect(nav.locator(".important")).toHaveCount(state.important ? 1 : 0);
  } else await expect(nav.locator(".nav-count")).toHaveCount(0);
  await overflow("Review initial");
  await snap("review-" + (persona === "asha" ? "asha" : persona === "jordan" ? "jordan" : "empty"));
  await page.setViewportSize({ width: 320, height: 915 });
  await overflow("Review at 320");
  await page.setViewportSize({ width, height });
  if (!state.count) {
    await expect(page.getByText("Nothing to review.", { exact: true })).toBeVisible();
    record("5 empty Review uses server count and has no badge");
    return;
  }
  if (persona === "asha") {
    const cards = page.locator('.review-card[data-kind="duplicate"]');
    await expect(cards).toHaveCount(2);
    await expect(cards.first()).toContainText("more than three days");
    const boxes = await cards
      .first()
      .locator(".review-comparison>div")
      .evaluateAll((nodes) =>
        nodes.map((n) => {
          const r = n.getBoundingClientRect();
          return { x: r.x, y: r.y, bottom: r.bottom };
        }),
      );
    if (width > 760) assert.ok(boxes[1].x > boxes[0].x);
    else assert.ok(boxes[1].y >= boxes[0].bottom);
    await expect(page.locator(".review-doubt")).toContainText("workshop");
    const doubts = page.locator('.review-card[data-kind="doubt"]');
    await expect(doubts.getByRole("button", { name: "Choose a category" })).toBeVisible();
    await quiesce();
    await control("recent-doubts", {});
    await go("review/");
    await waitCount(26);
    const repayment = doubts.filter({ hasText: "original expense" });
    const receipt = doubts.filter({ hasText: "rounding adjustment" });
    const match = repayment.getByRole("link", { name: "Advance for Dev Sen shared supplies" });
    await expect(match).toBeVisible();
    await expect(match).toHaveAttribute("href", /explorer\/\?month=2026-09&entry=/);
    await expect(receipt.getByText("Possible match")).toHaveCount(0);
    const withDoubts = await get();
    const saved = withDoubts.items.find((i) =>
      i.doubts?.some((d) => d.includes("rounding adjustment")),
    ).entries[0];
    for (const card of [repayment, receipt]) {
      await expect(card.getByRole("button", { name: "Choose a category" })).toHaveCount(0);
      await expect(card.getByRole("link", { name: "Edit everything" })).toBeVisible();
      await expect(card.getByRole("button", { name: "Looks right" })).toBeVisible();
    }
    await page.setViewportSize({ width: 320, height: 915 });
    await overflow("Recent doubts at 320");
    await page.setViewportSize({ width, height });
    await repayment.getByRole("link", { name: /View entries for/ }).click();
    await expect(page).toHaveURL(/explorer\/\?month=2026-09&day=12/);
    await go("review/");
    const attachment = receipt.getByRole("link", { name: "Open confirmation" });
    await expect(attachment).toHaveAttribute(
      "href",
      base.replace(new URL(base).origin, "") + "bills/" + saved.sources[0].slice(6),
    );
    await receipt.getByRole("link", { name: "Edit everything" }).click();
    const editor = page.getByRole("article", { name: "Edit entry" });
    await expect(editor.getByLabel("Description", { exact: true })).toHaveValue(saved.description);
    await editor.getByRole("button", { name: "Back", exact: true }).first().click();
    await expect(page).toHaveURL(base + "review/");
    await receipt.getByRole("link", { name: "Edit everything" }).click();
    await expect(page.getByRole("complementary", { name: "Review question" })).toContainText(
      "rounding adjustment",
    );
    const amount = editor.getByLabel("Amount", { exact: true });
    await expect(amount).toHaveCount(1);
    await snap("review-edit-entry");
    await amount.fill("191.50");
    // Category and account have their own names, and Create in the picker is the consent.
    const editCategory = editor.getByRole("combobox", { name: "Category", exact: true });
    await expect(editor.getByRole("combobox", { name: "Paid from", exact: true })).toHaveCount(1);
    const editedInto = "Expenses:Food:Moss Suppers";
    await createAccount(editCategory, editedInto);
    await expect(
      editor.getByRole("region", { name: "These accounts will be created" }),
    ).toContainText(editedInto);
    await expect(editor.getByRole("checkbox", { name: "Create " + editedInto })).toHaveCount(0);
    await overflow("Review edit with a new category");
    await snap("review-edit-new-category");
    await editor.getByLabel("Description", { exact: true }).fill("Moss Cafe corrected lunch");
    let releaseClose;
    const closeHeld = new Promise((resolve) => {
      releaseClose = resolve;
    });
    await page.route(
      "**/api/review/actions",
      async (route) => {
        await closeHeld;
        await route.continue();
      },
      { times: 1 },
    );
    try {
      const requested = page.waitForRequest("**/api/review/actions");
      await editor.getByRole("button", { name: "Save and finish review" }).click();
      assert.equal((await requested).postDataJSON().action, "acknowledge");
      const savedBeforeClose = await get();
      assert.ok(savedBeforeClose.items.some((item) => item.id === saved.id));
      assert.equal(savedBeforeClose.entries[saved.id].description, "Moss Cafe corrected lunch");
      assert.equal(savedBeforeClose.entries[saved.id].currentAccount, editedInto);
      assert.deepEqual(
        savedBeforeClose.entries[saved.id].postings
          .map((posting) => Number(posting.amount))
          .sort((a, b) => a - b),
        [-191.5, 191.5],
      );
      await expect(
        editor.getByRole("button", { name: "Back", exact: true }).first(),
      ).toBeDisabled();
    } finally {
      releaseClose();
    }
    await expect(page).toHaveURL(/review\//);
    await waitCount(25);
    await expect(receipt).toHaveCount(0);
    await expect(repayment).toBeVisible();
    await expect(page.locator("[id^='review-entry-']:focus")).toHaveCount(1);
    record("A review edit balances both amounts and waits for acknowledgement before returning");
    await reset();
    await control("recent-doubts", {});
    await go("review/");
    await receipt.getByRole("link", { name: "Edit everything" }).click();
    await editor.getByLabel("Description", { exact: true }).fill("Moss Cafe second lunch");
    await page.route(
      "**/api/review/actions",
      (route) => {
        expectInjectedHttp(page, route.request().url(), 409);
        return route.fulfill({ status: 409, json: { detail: "This question changed." } });
      },
      { times: 1 },
    );
    await editor.getByRole("button", { name: "Save and finish review" }).click();
    await expect(
      page.getByText("The edit is saved. The question is still in Review.", { exact: true }),
    ).toBeVisible({ timeout: 180000 });
    assert.equal((await get()).entries[saved.id].description, "Moss Cafe second lunch");
    await go("review/");
    await expect(receipt).toHaveCount(1);
    record("A review edit whose question could not be closed stays saved and in Review");
    await receipt.getByRole("button", { name: "Change category" }).click();
    const picker = receipt.getByRole("combobox", { name: "Category", exact: true });
    const refiled = Object.keys((await stage.json("data/accounts.json")).accounts).find(
      (name) => name.startsWith("Expenses:") && name !== saved.currentAccount,
    );
    await expect(receipt.getByRole("button", { name: "Save category" })).toBeDisabled();
    await checkUnsettledText({ field: picker, expect, overflow });
    await typeFullPath({ field: picker, expect, path: refiled });
    // With another category chosen, Save is on, and still stops at text that names nothing.
    const saveChosen = receipt.getByRole("button", { name: "Save category" });
    await checkUnsettledText({ field: picker, expect, save: saveChosen });
    assert.equal((await get()).entries[saved.id].currentAccount, saved.currentAccount);
    await chooseAccount(picker, refiled);
    await snap("review-change-category");
    await act(receipt.getByRole("button", { name: "Save category" }));
    await expect(receipt).toHaveCount(0);
    const moved = await get();
    assert.equal(moved.entries[saved.id].currentAccount, refiled);
    assert.ok(!moved.items.some((item) => item.id === saved.id));
    await expect(page.locator("[id^='review-entry-']:focus")).toHaveCount(1);
    record("Change category refiles the entry, closes its question and goes to the next card");
    await reset();
    await control("recent-doubts", {});
    await go("review/");
    await receipt.getByRole("button", { name: "Change category" }).click();
    const madeInCard = "Expenses:Food:Moss Lunches";
    let writes = 0;
    const countWrites = (request) => {
      if (request.method() === "POST" && request.url().endsWith("/api/review/actions")) writes++;
    };
    page.on("request", countWrites);
    await createAccount(picker, madeInCard);
    const saveCategory = receipt.getByRole("button", { name: "Save category" });
    await expect(saveCategory).toHaveAccessibleDescription(/^Creates this category/);
    await expect(receipt.getByRole("checkbox")).toHaveCount(0);
    assert.ok(!(await get()).accounts.includes(madeInCard), "Nothing is created before Save");
    await overflow("Review card with a new category");
    await snap("review-create-category");
    await act(saveCategory);
    await expect(receipt).toHaveCount(0);
    page.off("request", countWrites);
    const made = await get();
    assert.equal(writes, 1, "The new category, the entry and the question are one save");
    assert.ok(made.accounts.includes(madeInCard));
    assert.equal(made.entries[saved.id].currentAccount, madeInCard);
    assert.ok(!made.items.some((item) => item.id === saved.id));
    await expect(page.locator("[id^='review-entry-']:focus")).toHaveCount(1);
    record("Change category creates a new category in the card, in one save");
    await reset();
    await control("recent-doubts", { structured: true });
    await go("review/");
    const repaymentCard = page
      .locator(".review-card")
      .filter({ has: page.getByRole("button", { name: /Add details|It was for something else/ }) });
    await repaymentCard
      .getByRole("button", { name: /Add details|It was for something else/ })
      .click();
    const notes = repaymentCard.getByRole("textbox", { name: "What did this payment cover?" });
    assert.equal(
      await notes.evaluate((node) => {
        const dataTransfer = new DataTransfer();
        dataTransfer.setData("text/plain", "Fictional shared supplies");
        return node.dispatchEvent(
          new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer }),
        );
      }),
      true,
      "Review leaves a native text drop uncancelled",
    );
    await notes.fill("Fictional shared supplies");
    await act(repaymentCard.getByRole("button", { name: "Send details for review" }));
    await expect(page.locator(".review-notice.live-success")).toContainText(
      "Details saved for the next weekly review.",
    );
    await reset();
    const device = await browser.newContext({ viewport: { width, height }, colorScheme: theme });
    const second = await device.newPage();
    const secondErrors = [];
    second.on("pageerror", (e) => secondErrors.push(e.message));
    second.on("console", (m) => {
      if (m.type() === "error" && !benignConsole(m.text()) && !consumeInjected422(second, m))
        secondErrors.push(m.text());
    });
    try {
      await second.goto(base + "review/");
      await expect(second.locator(".server-review-content")).toBeVisible();
      await act(cards.first().getByRole("button", { name: "These are separate", exact: true }));
      await waitCount(23);
      await expect(page.getByText("Marked as separate.", { exact: true })).toBeVisible();
      await expect(page.locator(".review-notice.live-success")).toContainText(
        "Marked as separate.",
      );
      await snap("review-separate");
      await expect(second.locator(".review-count")).toContainText("23 waiting");
      record("5 one-click separation history and count synchronized across two devices");
      // Check these again: after a reload, twice in a row, and refused in a tab that is behind.
      const again = (tab) => tab.getByRole("button", { name: "Check these again", exact: true });
      const history = (tab) => tab.getByRole("button", { name: "Change history" }).click();
      await second.reload();
      await history(second);
      await expect(again(second)).toHaveCount(1);
      let catchUp;
      const behind = new Promise((resolve) => (catchUp = resolve));
      await second.route("**/api/review**", async (route) => {
        if (route.request().method() === "GET") await behind;
        await route.fallback();
      });
      for (const round of [1, 2]) {
        await page.reload();
        await history(page);
        await expect(again(page)).toHaveCount(1);
        if (round === 1) await snap("review-check-again");
        await act(again(page));
        await expect.poll(async () => (await get()).count, { timeout: 180000 }).toBe(24);
        await expect(again(page)).toHaveCount(0);
        await page.getByRole("button", { name: "Entries for review" }).click();
        await waitCount(24);
        if (round === 1) {
          expectInjectedHttp(second, base + "api/review/actions", 409);
          await again(second).click();
          await expect(second.locator(".action-state.failed")).toContainText(
            "already back in Review",
          );
        }
        await act(cards.first().getByRole("button", { name: "These are separate", exact: true }));
        await waitCount(23);
      }
      catchUp();
      await second.getByRole("button", { name: "Entries for review" }).click();
      await expect(second.locator(".review-count")).toContainText("23 waiting");
      record("Check these again returns a separated pair each time and refuses a stale tab");
      // Reads are refused while the host replaces the store, so the second device leaves too.
      await networkIdle(second);
      await second.goto("about:blank");
      await reset();
      await waitCount(24);
      await second.goto(base + "review/");
      await expect(second.locator(".review-count")).toContainText("24 waiting");
      await cards.first().getByRole("button", { name: "Same expense", exact: true }).click();
      let dialog = page.getByRole("dialog", { name: "Same expense?", exact: true });
      await expect(dialog).toBeVisible();
      await expect(dialog).toContainText("Tamarind Pantry");
      await expect(dialog).toContainText("Pantry restock");
      assert.doesNotMatch(await dialog.textContent(), /\b[0-9a-f]{16}\b|ST-072|RC-019/);
      await snap("review-confirm");
      await page.setViewportSize({ width: 320, height: 915 });
      await overflow("Merge dialog at 320");
      await page.setViewportSize({ width, height });
      await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
      await expect(dialog).toHaveCount(0, { timeout: 180000 });
      assert.equal((await get()).count, 24);
      const before = (await get()).items.find((i) => i.kind === "duplicate");
      const kept = before.entries.find((e) => e.id === before.kept_id),
        removed = before.entries.find((e) => e.id !== before.kept_id);
      await cards.first().getByRole("button", { name: "Same expense", exact: true }).click();
      dialog = page.getByRole("dialog", { name: "Same expense?", exact: true });
      const saving = await hold(page, base + "api/review/actions", { method: "POST" });
      await dialog.getByRole("button", { name: "Keep statement entry", exact: true }).click();
      await saving.ready;
      // The pressed button is off while it saves; focus waits on the dialog, not the page's top.
      await expect(page.locator(".dialog:focus, .dialog :focus")).toHaveCount(1);
      await saving.release();
      await waitCount(23);
      await expect(page.locator(".review-settled")).toContainText("Pantry restock");
      await snap("review-merged");
      state = await get();
      assert.equal(state.entries[removed.id], undefined);
      assert.deepEqual(state.entries[kept.id].postings, kept.postings);
      assert.ok(removed.sources.every((s) => state.entries[kept.id].sources.includes(s)));
      await expect(second.locator(".review-count")).toContainText("23 waiting");
      assert.deepEqual(secondErrors, []);
      record(
        "5 merge confirmation/cancel names human entries, preserves statement postings and moves receipts/notes",
      );
    } finally {
      await device.close();
    }
  }
  // Every populated persona exercises Follow-up and Resolve, using a genuinely
  // pending entry rather than a local-only decision.
  state = await get();
  const item = state.items.find((i) => i.kind === "pending"),
    entry = item.entries[0],
    initialCount = state.count;
  const account = "Expenses:Fictional Workshops";
  assert.ok(!state.accounts.includes(account));
  const open = async () => {
    await page
      .locator(".review-rest-row")
      .filter({ hasText: entry.description })
      .getByRole("button", { name: "Review", exact: true })
      .click();
    await expect(page.getByRole("dialog")).toBeVisible();
  };
  if (!(await page.locator(".review-rest-row").filter({ hasText: entry.description }).count()))
    await page.getByRole("button", { name: /Show .* more/ }).click();
  await open();
  let dialog = page.getByRole("dialog");
  const categoryPicker = () => dialog.getByRole("combobox", { name: "Category", exact: true });
  const createCategory = () => createAccount(categoryPicker(), account);
  // This one saves without submitting the form.
  await dialog.getByLabel("Notes (optional)", { exact: true }).fill("Checked invented receipt");
  await categoryPicker().fill("Zinnia nowhere");
  await dialog.getByRole("button", { name: "Ask the weekly reviewer", exact: true }).click();
  await expect(categoryPicker()).toBeFocused();
  await expect(categoryPicker()).toHaveValue("Zinnia nowhere");
  await categoryPicker().press("Escape");
  await expect(dialog).toBeVisible();
  await createCategory();
  await dialog.getByLabel("Label (optional)", { exact: true }).fill("Willow learning");
  await dialog.getByLabel("Notes (optional)", { exact: true }).fill("Checked invented receipt");
  const updated = page.waitForResponse(
    async (response) => {
      if (!new URL(response.url()).pathname.endsWith("/api/review/details") || !response.ok())
        return false;
      const version = (await response.json()).entries[entry.id]?.version;
      return Boolean(version) && version !== entry.version;
    },
    { timeout: 180000 },
  );
  updated.catch(() => {}); // Awaited below; an earlier failure must not leave it unhandled.
  await dialog.getByRole("button", { name: "Ask the weekly reviewer", exact: true }).click();
  await expect(dialog).toHaveCount(0, { timeout: 180000 });
  await waitCount(initialCount);
  state = await get();
  assert.equal(state.decisions[entry.id].status, "followup");
  assert.equal(state.decisions[entry.id].notes, "Checked invented receipt");
  assert.equal(state.entries[entry.id].description, entry.description);
  // The page reads the entry's new version after the save; a dialog opened before that keeps the old one.
  // networkIdle cannot wait for that read: the page has been idle once since it loaded.
  await updated;
  await settleTasks(page);
  await open();
  dialog = page.getByRole("dialog");
  await expect(categoryPicker()).toHaveAttribute(
    "title",
    item.reviewAccount ?? entry.currentAccount,
  );
  await expect(dialog.getByLabel("Label (optional)", { exact: true })).toHaveValue(
    entry.description,
  );
  const ledgerNotes = dialog.getByLabel(/^Existing note(?: \d+)?$/);
  for (const [index, note] of entry.notes.entries())
    await expect(ledgerNotes.nth(index)).toHaveValue(note);
  await expect(dialog.getByLabel("Notes (optional)", { exact: true })).toHaveValue("");
  await expect(
    dialog.getByText("Asked the weekly reviewer · Checked invented receipt", { exact: true }),
  ).toBeVisible();
  await createCategory();
  await dialog.getByLabel("Label (optional)", { exact: true }).fill("Willow learning");
  await dialog.getByLabel("Notes (optional)", { exact: true }).fill("Checked invented receipt");
  // Deliver the successful commit with an unreadable response: the app must keep
  // its recovery request, then safely retry the same ID after document reload.
  const forwarded = [];
  let submittedRequest;
  await page.route(
    "**/api/review/actions",
    forward(
      page,
      async (response, route) => {
        if (!response.ok()) throw Error("Resolve failed: " + (await response.text()));
        submittedRequest = route.request().postDataJSON();
        await route.fulfill({ status: 200, contentType: "application/json", body: "{" });
      },
      { failures: forwarded, fetch: { timeout: 180000 } },
    ),
    { times: 1 },
  );
  await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
  const failed = dialog.locator('.action-feedback [data-action-state="failed"]');
  await expect(failed).toBeVisible();
  assert.deepEqual(forwarded, [], "The forwarded resolve reached the server");
  await expect(failed.getByRole("button", { name: "Retry", exact: true })).toBeEnabled();
  await expect(dialog.getByLabel("Notes (optional)", { exact: true })).toHaveValue(
    "Checked invented receipt",
  );
  const manifest = await stage.json("ledger.json"),
    outboxKey =
      (manifest.review?.storageKey || `agentexpense-review-v2:${manifest.id}`) + ":outbox";
  assert.deepEqual(
    await page.evaluate((key) => JSON.parse(localStorage.getItem(key)), outboxKey),
    submittedRequest,
    "The active form retains the exact request, without inserting a recovery panel",
  );
  await expect(page.locator('[aria-label="Unsent review"]')).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Confirm", exact: true })).toBeEnabled({
    timeout: 180000,
  });
  await go("review/");
  await expect(page.locator('[aria-label="Unsent review"]')).toBeVisible();
  assert.equal(
    (await page.evaluate((key) => JSON.parse(localStorage.getItem(key)), outboxKey)).request_id,
    submittedRequest.request_id,
  );
  await page.getByRole("button", { name: "Retry saved request", exact: true }).click();
  await expect(page.locator('[aria-label="Unsent review"]')).toHaveCount(0, { timeout: 180000 });
  await waitCount(initialCount - 1);
  assert.equal(await page.evaluate((key) => localStorage.getItem(key), outboxKey), null);
  state = await get();
  assert.equal(state.entries[entry.id].status, "confirmed");
  assert.equal(state.entries[entry.id].description, "Willow learning");
  assert.ok(state.accounts.includes(account));
  assert.deepEqual(state.entries[entry.id].notes, [...entry.notes, "Checked invented receipt"]);
  assert.equal(
    state.history.filter(
      (h) => h.action === "confirm-pending" && h.changes.some((c) => c.entry_id === entry.id),
    ).length,
    1,
  );
  record(
    "5 Follow-up retains entry; Resolve saves account/label/notes; reload retries a lost response exactly once",
  );
  // Export an actual file, restore the disposable baseline, import and preview
  // it through the server, then compare the committed decision across contexts.
  const downloaded = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export decisions", exact: true }).click();
  const download = await downloaded;
  const file = join(stage.root, `review-${engine}-${theme}-${width}.json`);
  await download.saveAs(file);
  const payload = JSON.parse(await readFile(file, "utf8"));
  assert.equal(payload.reviewVersion, 2);
  await reset();
  await page.getByLabel("Import review decisions", { exact: true }).setInputFiles(file);
  dialog = page.getByRole("dialog", { name: "Move saved decisions", exact: true });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("decisions apply");
  await dialog.getByRole("button", { name: "Apply valid decisions", exact: true }).click();
  await expect(dialog).toHaveCount(0, { timeout: 180000 });
  state = await get();
  assert.ok(state.history.some((h) => h.action === "import"));
  assert.equal(state.decisions[entry.id].status, "resolved");
  assert.deepEqual(state.entries[entry.id].notes, [...entry.notes, "Checked invented receipt"]);
  record("5 version 2 Export/Import previews and applies valid decisions in a server commit");
  await reset();
  await overflow("Review after restoration");
}
