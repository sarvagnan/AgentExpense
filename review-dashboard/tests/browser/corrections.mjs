import assert from "node:assert/strict";
import { fixtureFile, apiGet, freshRules, networkIdle } from "./idle.mjs";
import { formatCalendarDate } from "../../scripts/date-time.mjs";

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
    get = apiGet(base);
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
  await networkIdle(page);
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
  await form.getByLabel("Description", { exact: true }).fill("Birch rent corrected");
  await form.getByText("More details", { exact: true }).click();
  await form.getByLabel("Reason (optional)").fill("Receipt confirmed the description");
  await form.getByRole("button", { name: "Show all postings", exact: true }).click();
  // posting accounts read as the app names them (values stay paths); one row per posting with a quiet remove.
  const postings = await form.locator(".hand-posting").evaluateAll((sets) =>
    sets.map((set) => {
      const account = set.querySelector(".account-picker-input"),
        row = set.querySelector(".hand-amount input").getBoundingClientRect(),
        remove = set.querySelector(".hand-remove");
      return {
        value: account?.title,
        shown: account?.value,
        remove: remove?.getAttribute("aria-label"),
        removeText: remove?.textContent,
        amountTop: row.top,
        selectTop: account?.getBoundingClientRect().top,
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
  await amount.fill(originalAmount);
  const other = form
    .getByRole("group", { name: "Posting 2", exact: true })
    .getByLabel("Amount", { exact: true });
  const otherAmount = await other.inputValue();
  await amount.fill(String(Number(originalAmount) * 2));
  await other.fill(String(Number(otherAmount) * 2));
  await save.click();
  await expect(form.getByText("This will unlink the payment")).toBeVisible();
  await expect(form.getByRole("button", { name: "Save anyway" })).toBeEnabled();
  assert.equal((await get("drafts/" + draftId + "/edit-status")).changed, false);
  await amount.fill(originalAmount);
  await other.fill(otherAmount);
  await expect(form.getByText("This will unlink the payment")).toHaveCount(0);
  await form.getByText("Payment and order numbers", { exact: true }).click();
  await form.getByLabel("Payment reference", { exact: true }).fill("PAY-42");
  await form.getByLabel("Order or invoice numbers (one per line)").fill("ORDER-12\nINVOICE-42");
  await form.getByText("Payment and order numbers", { exact: true }).click();
  await page.mouse.move(1, 1);
  await snap("correction-from-drafts");
  await form.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByText("Correction saved", { exact: true })).toBeVisible({
    timeout: 180000,
  });
  await snap("correction-saved");
  await page.getByRole("button", { name: "Back to Queue", exact: true }).click();
  await page.waitForURL(base + "queue/");
  const entryId = added.result.entry_id,
    month = yesterday.slice(0, 7);
  let savedName = "Birch rent corrected";
  for (const view of ["explorer", "journal"]) {
    await go(`${view}/?month=${month}&entry=${entryId}`);
    const details = page.getByRole("dialog");
    await expect(details).toBeVisible();
    await details.getByRole("button", { name: "Edit" }).click();
    await expect(form.getByLabel("Description", { exact: true })).toHaveValue(savedName);
    await form.getByText("Payment and order numbers", { exact: true }).click();
    await expect(form.getByLabel("Payment reference", { exact: true })).toHaveValue("PAY-42");
    await expect(form.getByLabel("Order or invoice numbers (one per line)")).toHaveValue(
      "ORDER-12\nINVOICE-42",
    );
    await form.getByText("Payment and order numbers", { exact: true }).click();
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
    await networkIdle(page);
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
  await go("add/");
  const laterWords = "Birch rent 110 " + seed.currency;
  await words.fill(laterWords);
  await guess.getByLabel("Payment date").fill("2026-12-10");
  await guess.getByLabel("Update the rule too", { exact: true }).check();
  await guess.getByRole("button", { name: "Add as usual", exact: true }).click();
  let later;
  await expect
    .poll(
      async () => {
        later = (await get("drafts?include_added=true")).find((d) => d.text === laterWords);
        return later?.state;
      },
      { timeout: 30000 },
    )
    .toBe("added");
  assert.equal(later.result.next_due, "2027-01-10");
  assert.equal(added.result.next_due, "2026-12-02");
  await go("queue/?correct=" + later.result.entry_id);
  // The short form has one amount for both sides.
  await form
    .getByLabel("Amount", { exact: true })
    .fill(String(Math.abs(Number(originalAmount) * 2)));
  await save.click();
  const dateLabel = formatCalendarDate(
    added.result.next_due,
    undefined,
    await page.evaluate(() => navigator.language),
  );
  await expect(
    form.getByRole("alert").filter({ hasText: "This will unlink the payment" }),
  ).toContainText("Next due " + dateLabel);
  await form.getByRole("button", { name: "Save anyway" }).click();
  await expect(page.getByText("Correction saved", { exact: true })).toBeVisible({ timeout: 30000 });
  const rules = await freshRules(expect, get);
  assert.equal(
    rules.rules.find((rule) => rule.id === seed.rules[0].id).date,
    added.result.next_due,
  );
  record("correction shows and saves the due date from before the payment moved it");
  await quiesce();
  const locked = await control("correction-statement", {});
  await go("explorer/?month=2026-11&entry=" + locked.entry_id);
  await page.getByRole("dialog").getByRole("button", { name: "Edit" }).click();
  await expect(form).toContainText(
    "Amounts, currencies, costs, posting count and paying accounts are locked",
  );
  const allPostings = form.getByRole("button", { name: "Show all postings", exact: true });
  if (await allPostings.count()) await allPostings.click();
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
    await networkIdle(page);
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
  const receipt = await fixtureFile(base, "receipt");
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
  await page.goto(base + "explorer/?month=2026-11&entry=" + added.result.entry_id);
  const receiptInspector = page.locator("#transaction-inspector");
  await expect(receiptInspector.getByRole("region", { name: "Receipt reading" })).toContainText(
    "The receipt says",
  );
  // a file's Open and Copy sit beside its name, not on a line of their own.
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
  await question.getByRole("button", { name: "Keep the entry" }).click();
  await expect(question).toContainText("Entry kept. Receipt notes saved.", { timeout: 180000 });
  record("6d usual saves first, reads filed receipt afterwards and records the owner choice");
  await go("queue/?correct=" + added.result.entry_id);
  await form.getByText("Payment and order numbers", { exact: true }).click();
  const payment = form.getByLabel("Payment reference", { exact: true });
  await expect(payment).toHaveValue("willow-receipt-reference");
  await form.getByRole("button", { name: "Move to order or invoice numbers" }).click();
  await expect(payment).toHaveValue("");
  await expect(form.getByLabel("Order or invoice numbers (one per line)")).toHaveValue(
    "willow-receipt-reference",
  );
  await overflow("review receipt numbers");
  await form.getByRole("button", { name: "Restore saved numbers" }).click();
  await expect(payment).toHaveValue("willow-receipt-reference");
  await form.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(form).toHaveCount(0);
  record("Receipt numbers can be moved and restored without changing the saved entry");
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  if (persona !== "asha") return;

  const date = "2026-11-02";
  await control("gate", { state: "ready" });
  await control("rules", { plannedReceipt: true });
  await control("receipt-answer", { date, amount: "10.00", currency: "USD" });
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
  await expect(reading).toContainText("Receipt details saved.", { timeout: 180000 });
  await expect(reading.getByRole("button", { name: "Use the receipt" })).toHaveCount(0);
  await snap("planned-receipt-agrees");
  record("Just added shows the original and planned amounts and accepts an equal foreign receipt");
  await overflow("planned conversion receipt");
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
}
