import { benignConsole } from "./console-filter.mjs";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { forward, hold, settleTasks } from "./held.mjs";

export async function runReviewLayout({
  page,
  width,
  expect,
  go,
  overflow,
  snap,
  record,
  format3 = false,
}) {
  const box = (locator) => locator.evaluate((node) => node.getBoundingClientRect().toJSON());
  const aligned = (a, b, label) =>
    assert.ok(Math.abs(a - b) <= 1, `${label}: ${a}px versus ${b}px`);
  await go("review/");
  const heading = page.getByRole("heading", { name: "Review", exact: true });
  const tabs = page.getByRole("navigation", { name: "Review sections" });
  const labels = ["Entries for review", "Weekly review", "Change history"];
  const entries = page.locator(".server-review-content");
  const firstCard = page.locator(".server-review .panel").first();
  await expect(entries).toBeVisible();
  await expect(firstCard).toBeVisible();
  await expect(tabs.getByRole("button")).toHaveText(labels);
  const initial = await box(tabs);
  // Switch through both destinations and return using the same row.
  for (const [tabName, panel] of [
    ["Weekly review", page.getByRole("region", { name: "Review status" })],
    ["Change history", page.getByRole("heading", { name: "Change history", exact: true })],
    ["Entries for review", firstCard],
  ]) {
    const tab = tabs.getByRole("button", { name: tabName, exact: true });
    await tab.click();
    await expect(panel).toBeVisible();
    await expect(tab).toHaveAttribute("aria-current", "page");
    await expect(tabs.getByRole("button")).toHaveText(labels);
    const current = await box(tabs);
    for (const key of ["x", "y", "height"])
      aligned(current[key], initial[key], `Review tab row ${key} on ${tabName}`);
    aligned(
      (await box(heading)).left,
      (await box(firstCard)).left,
      `Title and first card left edges on ${tabName}`,
    );
    if (tabName === "Weekly review")
      await expect(panel.getByText("Loading weekly review…", { exact: true })).toHaveCount(0);
    await overflow(tabName);
    await snap("review-layout-" + tabName.toLowerCase().replaceAll(" ", "-"));
  }
  aligned(
    (await box(heading)).left,
    (await box(tabs.getByRole("button").first())).left,
    "Title and first tab left edges",
  );
  const firstSection = entries.getByRole("heading", { name: /^(Waiting for review|Important)$/ });
  const gap =
    (await box((await firstSection.count()) ? firstSection : firstCard)).top - initial.bottom;
  assert.ok(gap >= 0 && gap <= 112, `Review list starts ${gap}px below the tabs`);
  record("Review tabs stay aligned and all three stay available above the list");

  await go("add/");
  const save = page.getByRole("region", { name: "Save entry" });
  // The format 3 stage runs after earlier saves, so Add shows the last result there.
  const status = format3
    ? save.locator("strong")
    : save.getByText("Ready when you are", { exact: true });
  await (format3 ? expect(status).toHaveText(/\S/) : expect(status).toBeVisible());
  const tools = page.locator(".composer-tools");
  const baseline = (locator) =>
    locator.evaluate((node) => {
      const text = [...node.childNodes].find(
        (child) => child.nodeType === Node.TEXT_NODE && child.textContent.trim(),
      );
      const marker = document.createElement("span");
      marker.style.cssText = "display:inline-block;width:0;height:0";
      // Put the marker in the text line, including for buttons with flex layout.
      const line = document.createElement("span");
      text.replaceWith(line);
      line.append(marker, text);
      const y = marker.getBoundingClientRect().bottom;
      line.replaceWith(text);
      return y;
    });
  const uploadLabel = tools.getByText("Upload", { exact: true });
  aligned(
    await baseline(uploadLabel),
    await baseline(tools.getByRole("button", { name: "Examples", exact: true })),
    "Upload and Examples baselines",
  );
  aligned(
    await baseline(uploadLabel),
    await baseline(tools.getByText("Photos, PDF, CSV, Excel", { exact: true })),
    "Upload and file type hint baselines",
  );
  aligned(
    await baseline(status),
    await baseline(save.getByRole("button", { name: "Continue", exact: true })),
    "Save status and Continue baselines",
  );
  if (width <= 760) {
    const gap = (await box(page.locator(".phone-live-nav"))).top - (await box(save)).bottom;
    assert.ok(gap >= 7, `Add save bar sits ${gap}px above phone navigation`);
  }
  await overflow("Add composer and save bar");
  await snap("review-layout-add");
  record("Add tool labels and save bar align with room above phone navigation");
}

export async function runReviewPoll({ page, base, width, expect, control, quiesce, record }) {
  const countsUrl = base + "api/review?summary=true",
    pollUrl = base + "api/review",
    detailsUrl = base + "api/review/details";
  const requests = [];
  page.on("request", (request) => {
    if ([countsUrl, pollUrl, detailsUrl].includes(request.url())) requests.push(request);
  });
  const forUrl = (url) => requests.filter((request) => request.url() === url);
  const badge = page
    .locator(width > 760 ? ".sidebar nav" : ".phone-live-nav")
    .locator('a[href$="review/"] .nav-count');
  const expectCount = async (count) =>
    count
      ? expect(badge).toContainText(new RegExp(`\\b${count}\\b`))
      : expect(badge).toHaveCount(0);
  await quiesce();
  await control("reset-review", {});
  const initial = await (await fetch(pollUrl)).json();
  await control("review-action-scenario", {});
  const seeded = await (await fetch(pollUrl)).json();
  const pending = seeded.items.find((item) =>
    item.entries.some((entry) => entry.description === "Willow review decision"),
  ).entries[0];
  const retention = await (await fetch(base + "api/entries/" + pending.id + "/retention")).json();
  assert.equal(retention.offered, true, retention.reason);
  const time = new Date("2026-11-01T12:00:00Z");
  await page.clock.install({ time });
  await page.clock.pauseAt(new Date(+time + 5000));
  await page.goto(base + "explorer/?month=2026-10&entry=" + pending.id);
  await expectCount(seeded.count);
  await settleTasks(page);
  assert.equal(forUrl(detailsUrl).length, 0);
  assert.equal(forUrl(pollUrl).length, 0);
  assert.equal(forUrl(countsUrl).length, 1);
  await page.clock.runFor(29999);
  await settleTasks(page);
  assert.equal(forUrl(countsUrl).length, 1, "The badge stays idle before 30 seconds");
  const heldBadge = await hold(page, countsUrl, {
    accept: (_body, response) => response.status() === 304,
    limit: 15000,
  });
  try {
    await page.clock.runFor(1);
    await heldBadge.ready;
    assert.ok((await forUrl(countsUrl)[1].allHeaders())["if-none-match"]);
    const details = page.locator("#transaction-inspector");
    await details.getByRole("button", { name: "Delete", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Move this entry to Trash?", exact: true });
    await dialog.getByRole("button", { name: "Move to Trash", exact: true }).click();
    await expectCount(seeded.count - 1);
    await heldBadge.release();
    await settleTasks(page);
    await expectCount(seeded.count - 1);
    assert.equal(forUrl(detailsUrl).length, 0);
  } finally {
    await heldBadge.release();
  }
  record(
    "Review badge uses a count-only 30-second poll and updates on a local save while an older reply is held",
  );

  await quiesce();
  await control("reset-review", {});
  await control("review-action-scenario", {});
  assert.ok((await fetch(base + "api/entries/" + pending.id + "/retention")).ok);
  requests.length = 0;
  await page.goto(base + "review/");
  const row = page.locator(".review-rest-row").filter({ hasText: "Willow review decision" });
  await expect(page.locator(".server-review-content")).toBeVisible();
  if (!(await row.count())) await page.getByRole("button", { name: /Show .* more/ }).click();
  await expect(row).toBeVisible();
  await settleTasks(page);
  assert.equal(forUrl(pollUrl).length, 1);
  assert.equal(forUrl(detailsUrl).length, 1);
  await page.clock.runFor(1999);
  await settleTasks(page);
  assert.equal(forUrl(pollUrl).length, 1, "Review waits two seconds between completed polls");
  const heldPoll = await hold(page, pollUrl, {
    accept: (_body, response) => response.status() === 304,
    limit: 15000,
  });
  try {
    await page.clock.runFor(1);
    await heldPoll.ready;
    assert.ok((await forUrl(pollUrl)[1].allHeaders())["if-none-match"]);
    await page.clock.runFor(5000);
    await settleTasks(page);
    assert.equal(forUrl(pollUrl).length, 2, "A held poll schedules no overlapping poll");
    const opener = row.getByRole("button", { name: "Review", exact: true });
    await opener.focus();
    await opener.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Review Willow review decision" });
    const notes = dialog.getByLabel("Notes (optional)", { exact: true });
    await expect(dialog.getByLabel("Ledger account")).toHaveValue("Expenses:Review Coverage");
    await expect(dialog.getByText("Waiting for a statement", { exact: true })).toBeVisible();
    const existing = dialog.getByLabel("Existing note", { exact: true });
    await expect(existing).toHaveValue("Waiting for the statement to show the charge.");
    await expect(notes).toHaveValue("");
    await expect(dialog.getByRole("button", { name: "Confirm", exact: true })).toBeEnabled();
    await existing.fill("The fictional entry has been checked.");
    const before = await existing.boundingBox();
    await heldPoll.release();
    await settleTasks(page);
    assert.equal(forUrl(detailsUrl).length, 1, "A 304 does not reload Review entries");
    await expect(existing).toHaveValue("The fictional entry has been checked.");
    await expect(existing).toBeFocused();
    const after = await existing.boundingBox();
    for (const key of ["x", "y"]) assert.ok(Math.abs(before[key] - after[key]) <= 2);
    await existing.press("Escape");
    await expect(opener).toBeFocused();
    await row.getByRole("checkbox", { name: "Select Willow review decision" }).check();
    await expect(page.getByRole("button", { name: "Confirm selected" })).toBeEnabled();
    await opener.focus();
    await opener.press("Enter");
    await expect(existing).toHaveValue("The fictional entry has been checked.");
    await dialog.getByRole("button", { name: "Confirm", exact: true }).press("Enter");
    await expect(dialog).toHaveCount(0, { timeout: 180000 });
    await expect(opener).toHaveCount(0);
    await expect(page.locator('div[tabindex="-1"]:has(> .server-review-content)')).toBeFocused();
    // While a writer holds the lock, format 2 Review answers its last reply marked fresh:false.
    await expect
      .poll(async () => {
        const details = await (await fetch(detailsUrl)).json();
        return details.fresh === false ? "not fresh" : details.entries[pending.id].notes;
      })
      .toEqual(["The fictional entry has been checked."]);
  } finally {
    await heldPoll.release();
  }
  record("Review keeps pending prefill, keyboard focus and selection usable during a held poll");
  await quiesce();
  await control("reset-review", {});
  assert.equal((await (await fetch(pollUrl)).json()).count, initial.count);
}

export async function runReview({
  browser,
  context,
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
    const device = await browser.newContext({ viewport: { width, height }, colorScheme: theme });
    const second = await device.newPage();
    const secondErrors = [];
    second.on("pageerror", (e) => secondErrors.push(e.message));
    second.on("console", (m) => {
      if (m.type() === "error" && !benignConsole(m.text())) secondErrors.push(m.text());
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
      await expect(page.getByRole("button", { name: "Undo", exact: true })).toHaveCount(0);
      record("5 one-click separation history and count synchronized across two devices");
      await quiesce();
      await control("reset-review", {});
      await go("review/");
      await waitCount(24);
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
      await dialog.getByRole("button", { name: "Keep statement entry", exact: true }).click();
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
  await dialog.getByLabel("Ledger account", { exact: true }).fill(account);
  await dialog.getByLabel("Label (optional)", { exact: true }).fill("Willow learning");
  await dialog.getByLabel("Notes (optional)", { exact: true }).fill("Checked invented receipt");
  await dialog.getByRole("button", { name: "Mark for Follow-up", exact: true }).click();
  await expect(dialog).toHaveCount(0, { timeout: 180000 });
  await waitCount(initialCount);
  state = await get();
  assert.equal(state.decisions[entry.id].status, "followup");
  assert.equal(state.decisions[entry.id].notes, "Checked invented receipt");
  assert.equal(state.entries[entry.id].description, entry.description);
  await open();
  dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("Ledger account", { exact: true })).toHaveValue(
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
    dialog.getByText("Follow-up · Checked invented receipt", { exact: true }),
  ).toBeVisible();
  await dialog.getByLabel("Ledger account", { exact: true }).fill(account);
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
  await dialog.getByRole("button", { name: "Resolve", exact: true }).click();
  const failed = dialog.locator('.action-feedback [data-action-state="failed"]');
  await expect(failed).toBeVisible();
  await expect(failed.getByRole("button", { name: "Retry", exact: true })).toBeEnabled();
  await expect(dialog.getByLabel("Notes (optional)", { exact: true })).toHaveValue(
    "Checked invented receipt",
  );
  const manifest = JSON.parse(await readFile(join(stage.ledger, "ledger.json"))),
    outboxKey =
      (manifest.review?.storageKey || `agentexpense-review-v2:${manifest.id}`) + ":outbox";
  assert.deepEqual(
    await page.evaluate((key) => JSON.parse(localStorage.getItem(key)), outboxKey),
    submittedRequest,
    "The active form retains the exact request, without inserting a recovery panel",
  );
  await expect(page.locator('[aria-label="Unsent review"]')).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Resolve", exact: true })).toBeEnabled({
    timeout: 180000,
  });
  assert.deepEqual(forwarded, [], "The forwarded resolve reached the server");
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
  state = await get();
  const ordinary = state.items.find((i) => i.kind === "pending").entries[0];
  const key =
    JSON.parse(await readFile(join(stage.ledger, "ledger.json"))).review?.storageKey ||
    `agentexpense-review-v2:${JSON.parse(await readFile(join(stage.ledger, "ledger.json"))).id}`;
  await page.evaluate(
    ({ key, id }) =>
      localStorage.setItem(
        key,
        JSON.stringify({
          [id]: {
            status: "followup",
            account: "",
            label: "",
            notes: "Move my saved work",
            updatedAt: "2026-11-01T12:00:00Z",
          },
        }),
      ),
    { key, id: ordinary.id },
  );
  await go("review/");
  await expect(
    page.getByText("Move 1 saved decisions into the ledger?", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Preview saved decisions", exact: true }).click();
  dialog = page.getByRole("dialog", { name: "Move saved decisions", exact: true });
  await expect(dialog).toContainText("1 decisions apply");
  await dialog.getByRole("button", { name: "Apply valid decisions", exact: true }).click();
  await expect(dialog).toHaveCount(0, { timeout: 180000 });
  await expect(
    page.getByText("Move 1 saved decisions into the ledger?", { exact: true }),
  ).toHaveCount(0);
  assert.equal((await get()).decisions[ordinary.id].notes, "Move my saved work");
  await page.evaluate((key) => {
    localStorage.removeItem(key);
    localStorage.removeItem(key + ":later");
  }, key);
  record("5 legacy per-ledger browser decisions prompt, preview and audited migration");
  await reset();
  await overflow("Review after restoration");
}
