import assert from "node:assert/strict";
import { hold } from "./held.mjs";
import { expectInjectedHttp } from "./expected-errors.mjs";

export async function runCorrections({
  page,
  base,
  persona,
  expect,
  control,
  go,
  refresh,
  overflow,
  snap,
  record,
  quiesce,
  resetDrafts,
}) {
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  const seed = await control("rules", {}),
    get = async (path) => {
      const r = await fetch(base + "api/" + path);
      assert.ok(r.ok, await r.clone().text());
      return r.json();
    };
  // The same UTC instant falls on different local calendar dates in the matrix.
  await page.clock.setFixedTime(new Date("2026-11-02T00:30:00Z"));
  await go("add/");
  const words = page.locator("#expense-words"),
    guess = page.getByRole("complementary", { name: "Usual payment" });
  await words.fill("Birch rent today");
  await expect(guess).toBeVisible();
  const today = await page.evaluate(() => {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  });
  await expect(guess.getByLabel("Payment date")).toHaveValue(today);
  await words.fill("Birch rent yesterday");
  const yesterday = await page.evaluate(() => {
    const now = new Date();
    now.setDate(now.getDate() - 1);
    return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
  });
  await expect(guess.getByLabel("Payment date")).toHaveValue(yesterday);
  await expect(guess).toContainText("(yesterday)");
  await expect(guess.getByRole("button", { name: "Add as usual" })).toBeEnabled();
  await page.mouse.move(1, 1);
  await snap("usual-typed-date");
  await guess.getByLabel("Payment date").fill("");
  await expect(guess.getByRole("button", { name: "Add as usual" })).toBeDisabled();
  await guess.getByLabel("Payment date").fill(yesterday);
  await guess.getByRole("button", { name: "Not this", exact: true }).click();
  await expect(guess).toHaveCount(0);
  await words.fill("Birch rent yesterday please");
  await expect
    .poll(
      async () =>
        (await get("drafts")).find((d) => d.text === "Birch rent yesterday please")?.declined_rules,
    )
    .toEqual([seed.rules[0].id]);
  await page.waitForLoadState("networkidle");
  await page.reload();
  await expect(words).toHaveValue("Birch rent yesterday please");
  await expect(guess).toHaveCount(0);
  await page.evaluate(() => localStorage.removeItem("ledger-add-v1"));
  await page.reload();
  await expect(words).toHaveValue("Birch rent yesterday please");
  await expect(guess).toHaveCount(0);
  await words.fill("Clover 40 " + seed.currency);
  await expect(guess.getByLabel("Which rule did you mean?")).toBeVisible();
  await guess.getByRole("button", { name: "Not this", exact: true }).click();
  await expect(guess).toHaveCount(0);
  await expect
    .poll(
      async () =>
        (await get("drafts")).find((d) => d.text === "Clover 40 " + seed.currency)?.declined_rules
          ?.length,
    )
    .toBe(3);
  record(
    "6d typed local date and monotonic Not this across changed words, reload, recovery and pick list",
  );
  await resetDrafts({ persona, empty: true });
  await go("add/");
  await words.fill("Birch rent yesterday");
  await expect(guess.getByRole("button", { name: "Add as usual" })).toBeEnabled();
  await guess.getByRole("button", { name: "Add as usual" }).click();
  let added;
  await expect
    .poll(
      async () => {
        added = (await get("drafts?include_added=true")).find(
          (d) => d.text === "Birch rent yesterday",
        );
        return added?.state;
      },
      { timeout: 180000 },
    )
    .toBe("added");
  await go("queue/?correct=" + added.result.entry_id);
  await expect(page.getByRole("article", { name: "Edit entry", exact: true })).toBeVisible();
  const form = page.getByRole("article", { name: "Edit entry", exact: true });
  await expect(form.getByLabel("Date", { exact: true })).toHaveValue(yesterday);
  // One "Edit entry" heading (the page's); the panel names the entry. Controls use the system's buttons.
  await expect(page.getByRole("heading", { name: "Edit entry", exact: true })).toHaveCount(1);
  await expect(form.getByRole("button", { name: "Attach files", exact: true })).toBeVisible();
  await expect(form.locator('section[aria-label="Saved sources"]:not(:has(input))')).toHaveCount(0);
  await expect(form).toContainText("No changes yet");
  await expect(form.getByText("Agent doubts", { exact: true })).toHaveCount(0);
  await form.getByLabel("Description", { exact: true }).fill("Birch rent corrected");
  await form.getByLabel("Reason (optional)").fill("Receipt confirmed the description");
  // C16 / B-2 P16: posting accounts read as the app names them (values stay paths); one row per posting with a quiet remove.
  const postings = await form.locator(".hand-posting").evaluateAll((sets) =>
    sets.map((set) => {
      const select = set.querySelector("select"),
        row = set.querySelector("input:not([type=checkbox])").getBoundingClientRect(),
        remove = set.querySelector(".hand-remove");
      return {
        value: select?.value,
        shown: select?.selectedOptions[0]?.textContent,
        remove: remove?.getAttribute("aria-label"),
        removeText: remove?.textContent,
        amountTop: row.top,
        selectTop: select?.getBoundingClientRect().top,
      };
    }),
  );
  assert.ok(postings.length >= 2);
  for (const [i, posting] of postings.entries()) {
    assert.match(posting.value, /:/, "The value is the ledger path");
    assert.doesNotMatch(
      posting.shown,
      /^(Expenses|Assets|Liabilities|Income|Equity):/,
      `Posting ${i + 1} shows a name, not a path: ${posting.shown}`,
    );
    assert.equal(posting.remove, `Remove posting ${i + 1}`);
    assert.equal(posting.removeText, "", "Remove is an icon button");
  }
  const addPosting = await form
      .getByRole("button", { name: "Add posting", exact: true })
      .boundingBox(),
    formBox = await form.boundingBox();
  assert.ok(addPosting.width < formBox.width / 2, "Add posting is not a full-width bar");
  const amount = form
    .getByRole("group", { name: "Posting 1", exact: true })
    .getByLabel("Amount", { exact: true });
  const originalAmount = await amount.inputValue();
  const draftId = (await get("drafts")).find(
    (row) => row.correction?.entry_id === added.result.entry_id,
  ).id;
  const save = form.getByRole("button", { name: "Save", exact: true });
  await amount.fill("wrong");
  await save.click();
  await expect(amount).toBeFocused();
  await expect(amount).toHaveAccessibleDescription(/Enter a number/);
  await expect(form.getByRole("alert")).toContainText("Posting 1");
  assert.equal((await get("drafts/" + draftId + "/edit-status")).changed, false);
  await snap("save-checks-edit-error");

  const preview = await hold(page, "**/api/drafts/" + draftId + "/hand-form", { method: "POST" });
  try {
    await save.click();
    await preview.ready;
    const pending = form.getByRole("button", { name: "Saving…", exact: true });
    await expect(pending).toBeDisabled();
    const description = form.getByLabel("Description", { exact: true });
    const fieldY = () =>
      description.evaluate(
        (input) =>
          input.getBoundingClientRect().top - input.closest("article").getBoundingClientRect().top,
      );
    const before = await fieldY();
    await description.fill("Birch rent corrected while checking");
    await preview.release();
    await expect(save).toBeEnabled();
    await expect(description).toBeFocused();
    await expect(description).toHaveValue("Birch rent corrected while checking");
    await expect(form.locator('[role="alert"]')).toHaveCount(0);
    assert.ok(Math.abs((await fieldY()) - before) <= 2);
    assert.equal((await get("drafts/" + draftId + "/edit-status")).changed, false);
    await description.fill("Birch rent corrected");
  } finally {
    await preview.release();
  }
  record("Save ignores an obsolete held check while typing in Edit entry");
  await amount.fill(originalAmount);
  await page.mouse.move(1, 1);
  await snap("correction-from-drafts");
  await form.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByText("Correction saved", { exact: true })).toBeVisible({
    timeout: 180000,
  });
  await snap("correction-saved");
  await page.getByRole("button", { name: "Back to Queue", exact: true }).click();
  const entryId = added.result.entry_id,
    month = yesterday.slice(0, 7);
  let savedName = "Birch rent corrected";
  for (const view of ["explorer", "journal"]) {
    await go(`${view}/?month=${month}&entry=${entryId}`);
    const details = page.getByRole("dialog");
    await expect(details).toBeVisible();
    await details.getByRole("button", { name: "Edit" }).click();
    await expect(form.getByLabel("Description", { exact: true })).toHaveValue(savedName);
    // Edit entry keeps the view it came from selected, never Queue.
    const label = view === "explorer" ? "Explorer" : "Journal",
      wide = (page.viewportSize()?.width || 0) > 760;
    if (wide) {
      await expect(page.locator('.sidebar nav a[aria-current="page"]')).toHaveAttribute(
        "title",
        label,
      );
      await expect(page.locator('.sidebar nav a[href$="queue/"]')).not.toHaveAttribute(
        "aria-current",
        "page",
      );
    } else {
      await expect(
        page.locator('.phone-live-nav > button[aria-controls="phone-more-views"]'),
      ).toHaveAttribute("aria-current", "page");
      await expect(page.locator('.phone-live-nav a[href$="queue/"]')).not.toHaveAttribute(
        "aria-current",
        "page",
      );
    }
    await snap("correction-from-" + view);
    savedName += " · " + view;
    await form.getByLabel("Description", { exact: true }).fill(savedName);
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Correction saved", { exact: true })).toBeVisible({
      timeout: 180000,
    });
    await refresh();
    await page.waitForLoadState("networkidle");
    await expect(page.getByText("Correction saved", { exact: true })).toBeVisible();
    await overflow("correction " + view);
    await snap("correction-" + view + "-saved");
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await expect(details.getByRole("button", { name: "Edit" })).toBeVisible();
    assert.ok(page.url().includes(view + "/"));
    await expect(details).toContainText(savedName);
    await details.getByRole("button", { name: "Close details" }).click();
  }
  record("6d correction from Drafts, Explorer and Journal with saved identity and Back targets");
  await quiesce();
  const locked = await control("correction-statement", {});
  await go("explorer/?month=2026-11&entry=" + locked.entry_id);
  await page.getByRole("dialog").getByRole("button", { name: "Edit" }).click();
  await expect(form).toContainText(
    "Amounts, currencies, costs, posting count and paying accounts are locked",
  );
  for (const input of await form.getByLabel("Amount", { exact: true }).all())
    await expect(input).toHaveAttribute("readonly", "");
  for (const input of await form.getByLabel("Currency", { exact: true }).all())
    await expect(input).toHaveAttribute("readonly", "");
  await expect(
    form
      .getByRole("group", { name: "Posting 2", exact: true })
      .getByLabel("Account", { exact: true }),
  ).toHaveAttribute("readonly", "");
  await expect(form.getByLabel("Description", { exact: true })).toBeEditable();
  await snap("correction-statement-locked");
  await form.getByRole("button", { name: "Back", exact: true }).click();
  await page.getByRole("button", { name: "Close details" }).click();
  record("6d statement correction fields look and behave read-only");
  if (persona === "jordan") {
    // A ledger's own extension (Jordan's fictional "learning"): entry details list its values by field name,
    // and Edit entry has one control per field type, saved through the same correction.
    const fact = (section, name) =>
      section.locator("dt", { hasText: name }).locator("xpath=following-sibling::dd[1]");
    await go("explorer/?month=2026-09&entry=0000000000000104");
    let details = page.getByRole("dialog");
    await expect(details).toBeVisible();
    let learning = details.getByRole("region", { name: "Learning", exact: true });
    await expect(fact(learning, "Course")).toHaveText("Maple Workshop pottery basics");
    await expect(fact(learning, "Level")).toHaveText("beginner");
    await expect(fact(learning, "Sessions")).toHaveText("3");
    await expect(fact(learning, "Certificate")).toHaveText("No");
    await expect(learning.locator("dt", { hasText: "Next session" })).toHaveCount(0);
    await details.getByRole("button", { name: "Edit" }).click();
    const group = form.getByRole("group", { name: "Learning", exact: true });
    await expect(group.getByLabel(/^Course/)).toHaveValue("Maple Workshop pottery basics");
    await expect(group.getByLabel(/^Hours/)).toHaveValue("6");
    await expect(group.getByLabel(/^Level/)).toHaveValue("beginner");
    await expect(group.getByLabel(/^Sessions/)).toHaveValue("3");
    await expect(group.getByLabel(/^Certificate/)).toHaveValue("no");
    await expect(group.getByLabel(/^Next session/)).toHaveValue("");
    await group.getByLabel(/^Sessions/).fill("4");
    await group.getByLabel(/^Next session/).fill("2026-11-20");
    await group.getByLabel(/^Certificate/).selectOption("yes");
    await overflow("Edit entry with a custom extension");
    await snap("correction-extension");
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Correction saved", { exact: true })).toBeVisible({
      timeout: 180000,
    });
    await refresh();
    await page.waitForLoadState("networkidle");
    await go("explorer/?month=2026-09&entry=0000000000000104");
    details = page.getByRole("dialog");
    learning = details.getByRole("region", { name: "Learning", exact: true });
    await expect(fact(learning, "Sessions")).toHaveText("4");
    await expect(fact(learning, "Certificate")).toHaveText("Yes");
    await expect(fact(learning, "Next session")).not.toHaveText("");
    await details.getByRole("button", { name: "Close details" }).click();
    record("6h custom extension values in entry details and per-type Edit entry controls");
  }
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  await control("rules", {});
  await control("receipt-answer", { date: "2026-11-01", amount: "120.00" });
  await page.clock.setFixedTime(new Date("2026-11-02T12:00:00Z"));
  await go("add/");
  await words.fill("Birch rent today");
  const receipt = Buffer.from(
    await (await fetch(base + "__test/receipt", { method: "POST" })).arrayBuffer(),
  );
  await page
    .getByLabel("Upload files", { exact: true })
    .setInputFiles({ name: "Willow-receipt.png", mimeType: "image/png", buffer: receipt });
  await expect(page.locator(".pending-upload")).toHaveCount(0);
  await expect(guess.getByRole("button", { name: "Add as usual" })).toBeEnabled();
  await guess.getByRole("button", { name: "Add as usual" }).click();
  await expect
    .poll(
      async () => {
        added = (await get("drafts?include_added=true")).find((d) => d.text === "Birch rent today");
        return added?.receipt_reading?.state;
      },
      { timeout: 180000 },
    )
    .toBe("question");
  await page.evaluate(() => {
    for (const key of Object.keys(sessionStorage))
      if (key.startsWith("ledger-add-visit-")) sessionStorage.removeItem(key);
  });
  await go("explorer/?month=2026-11&entry=" + added.result.entry_id);
  const receiptInspector = page.locator("#transaction-inspector");
  await expect(receiptInspector.getByRole("region", { name: "Receipt reading" })).toContainText(
    "The receipt says",
  );
  // C15: a file's Open and Copy sit beside its name, not on a line of their own.
  const evidence = await receiptInspector
    .locator(".source-list li")
    .first()
    .evaluate((item) => {
      const name = item.querySelector(".path").getBoundingClientRect(),
        actions = item.querySelector(".source-actions").getBoundingClientRect();
      return {
        nameTop: name.top,
        actionsTop: actions.top,
        actionsBottom: actions.bottom,
        nameBottom: name.bottom,
        nameRight: name.right,
        actionsLeft: actions.left,
      };
    });
  assert.ok(
    evidence.actionsTop < evidence.nameBottom && evidence.actionsLeft >= evidence.nameRight - 1,
    `Open sits beside the file name (${JSON.stringify(evidence)})`,
  );
  await snap("receipt-question-inspector");
  await receiptInspector.getByRole("button", { name: "Close details" }).click();
  record("6f C pending receipt questions remain reachable from Explorer without the Add visit");
  await go("add/?draft=" + added.id);
  await page.locator(".receipt-inline").getByRole("button", { name: "More", exact: true }).click();
  const question = page.getByRole("region", { name: "Receipt reading" });
  await expect(question).toContainText("The receipt says");
  await overflow("receipt question");
  await snap("receipt-question");
  if (page.viewportSize().width >= 1001) {
    const widths = await page.locator(".add-page").evaluate((node) => {
      const style = getComputedStyle(node),
        available =
          node.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      const regions = [".page-header", ".add-layout", ".add-savebar", ".just-added"].map(
        (selector) => [selector, node.querySelector(selector).getBoundingClientRect().width],
      );
      return { available, regions };
    });
    assert.ok(widths.available > 1130, "The desktop case has space beyond the former cap");
    for (const [region, width] of widths.regions)
      assert.ok(Math.abs(width - widths.available) < 1, `${region} uses the available Add width`);
    record("Add header, composer, save bar, and Just added fill the desktop width");
  }
  await question.getByRole("button", { name: "Keep the entry" }).click();
  await expect(question).toContainText("Entry kept. Receipt notes saved.", { timeout: 180000 });
  const savedRule = page
    .locator(".just-added-row")
    .getByText("Usual payment saved", { exact: true });
  await expect(savedRule).toBeVisible();
  const receiptStatus = await question
      .getByText("Entry kept. Receipt notes saved.", { exact: true })
      .boundingBox(),
    ruleHeading = await savedRule.boundingBox();
  assert.ok(
    ruleHeading.y - receiptStatus.y - receiptStatus.height < 32,
    "The resolved receipt releases its feedback space",
  );
  record("Keeping the entry collapses the receipt feedback space");
  record("6d usual saves first, reads filed receipt afterwards and records the owner choice");
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  if (persona !== "asha") return;

  const date = "2026-11-02";
  for (const amount of ["10.00", "11.00"]) {
    await control("gate", { state: "ready" });
    await control("rules", { plannedReceipt: true });
    await control("receipt-answer", { date, amount, currency: "USD" });
    await page.clock.setFixedTime(new Date(date + "T12:00:00Z"));
    await go("add/");
    await words.fill("Lantern journal 10 USD today");
    await page
      .getByLabel("Upload files", { exact: true })
      .setInputFiles({ name: "Lantern-receipt.png", mimeType: "image/png", buffer: receipt });
    await expect(page.locator(".pending-upload")).toHaveCount(0);
    const add = guess.getByRole("button", { name: "Add as usual" });
    await expect(add).toBeEnabled();
    await add.click();
    const card = page
      .locator(".just-added-row")
      .filter({ has: page.getByRole("heading", { name: /Lantern journal/ }) })
      .first();
    await expect(card.getByRole("heading")).toHaveText(
      /Lantern journal · \$10\.00 \(₹1,000\.00 planned\)/,
      { timeout: 180000 },
    );
    const reading = card.getByRole("region", { name: "Receipt reading" });
    if (amount === "10.00") {
      await expect(reading).toContainText("Receipt details saved.", { timeout: 180000 });
      await expect(reading.getByRole("button", { name: "Use the receipt" })).toHaveCount(0);
      await snap("planned-receipt-agrees");
      record(
        "Just added shows the original and planned amounts and accepts an equal foreign receipt",
      );
    } else {
      const use = reading.getByRole("button", { name: "Use the receipt" }),
        keep = reading.getByRole("button", { name: "Keep the entry" });
      await expect(reading).toContainText("Receipt: $11.00 · Entry: $10.00", { timeout: 180000 });
      const held = await hold(page, "**/api/drafts/*/receipt-choice", {
        method: "POST",
        transform: (body, response) => {
          if (response.status() === 409) expectInjectedHttp(page, response.url(), 409);
          return body;
        },
      });
      try {
        const before = await keep.boundingBox();
        await use.click();
        await held.ready;
        const during = await keep.boundingBox();
        for (const key of ["x", "y", "width", "height"])
          assert.ok(Math.abs(during[key] - before[key]) < 1, key);
        await words.fill("Another fictional purchase");
      } finally {
        await held.release();
      }
      await expect(card).toContainText("Use Edit entry to allocate it, or Keep the entry.");
      await expect(
        page.getByText(/The receipt changes a split payment or currency conversion/),
      ).toHaveCount(1);
      await expect(card.getByRole("button", { name: "Retry", exact: true })).toHaveCount(0);
      await expect(keep).toBeEnabled();
      await expect(words).toHaveValue("Another fictional purchase");
      await snap("planned-receipt-needs-edit");
      await keep.click();
      await expect(reading).toContainText("Entry kept. Receipt notes saved.", { timeout: 180000 });
      record(
        "A held foreign receipt refusal preserves composer input and appears once without Retry",
      );
    }
    await overflow("planned conversion receipt");
    await quiesce();
    await control("reset-review", {});
    await resetDrafts({ persona, empty: true });
  }
}
