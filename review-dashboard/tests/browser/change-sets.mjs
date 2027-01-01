import assert from "node:assert/strict";
import { checkUnsettledText, typeFullPath } from "./account-picker.mjs";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { refuseWordsAfterEscape } from "./fix-in-words.mjs";

/** Changing several entries together from Explorer, and from weekly review findings. */
export async function runChangeSets({
  page,
  base,
  expect,
  control,
  go,
  overflow,
  snap,
  record,
  quiesce,
}) {
  await quiesce();
  await control("reset-review", {});
  const seed = await control("change-sets", {});
  const dialog = page.getByRole("dialog", { name: /^(Change|Check) \d/ });
  const saves = [];
  const count = (request) => {
    if (request.url().endsWith("/api/changes")) saves.push(request.postDataJSON());
  };
  page.on("request", count);
  try {
    await go("explorer/?month=2026-10&q=willow");
    const list = page.locator(".entries-panel");
    await list.getByRole("button", { name: "Select", exact: true }).click();
    const bar = list.getByRole("group", { name: "Selected entries" });
    await expect(bar.getByRole("button", { name: "Change…" })).toBeDisabled();
    // Keyboard: arrows move between rows, Space selects.
    const novel = list.getByRole("checkbox", { name: /Willow novel/ }),
      atlas = list.getByRole("checkbox", { name: /Willow atlas/ });
    await atlas.focus();
    await page.keyboard.press("Space");
    await expect(atlas).toBeChecked();
    await page.keyboard.press("ArrowDown");
    await expect(novel).toBeFocused();
    await page.keyboard.press("Space");
    await expect(bar.getByRole("status")).toHaveText("2 selected");
    // A pointer anywhere on the row toggles it once.
    await novel.locator("xpath=ancestor::tr").locator("td.num").click();
    await expect(novel).not.toBeChecked();
    await list.getByText("Willow novel", { exact: true }).click();
    await expect(novel).toBeChecked();
    await overflow("Explorer selection");
    await snap("change-set-selection");

    await bar.getByRole("button", { name: "Change…" }).click();
    await expect(dialog.getByRole("heading")).toHaveText("Change 2 entries");
    await expect(dialog.getByLabel("New category", { exact: true })).toBeFocused();
    await snap("change-set-form");
    const field = dialog.getByLabel("What to change");
    await field.selectOption("words");
    await dialog.getByLabel("What should change?").fill("Put these under Library");
    await refuseWordsAfterEscape({ page, base, expect, dialog });
    record("change-set: repeated Escape keeps a failed words request visible");
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await bar.getByRole("button", { name: "Change…" }).click();
    const category = dialog.getByRole("combobox", { name: "New category" });
    await category.fill("Líbrary willow");
    const choices = dialog.getByRole("listbox");
    await expect(choices.getByRole("option", { name: /Willow Library/ })).toBeVisible();
    await expect(choices.getByRole("option", { name: /^Create/ })).toHaveCount(0);
    await snap("change-set-picker");
    await category.press("Escape");
    await expect(dialog).toBeVisible();
    await expect(category).toHaveValue("");
    await category.fill("Líbrary willow");
    await category.press("Home");
    await category.press("Enter");
    await expect(category).toHaveAttribute("title", "Expenses:Learning:Willow Library");
    await checkUnsettledText({
      field: category,
      expect,
      save: dialog.getByRole("button", { name: "Preview changes" }),
      overflow,
    });
    await typeFullPath({ field: category, expect, path: "Expenses:Learning:Willow Library" });
    record("Account picker searches any word order and accent, and Escape leaves the dialog open");
    await dialog.getByRole("button", { name: "Preview changes" }).click();
    await expect(dialog.getByRole("heading", { level: 2 })).toHaveText("Check 3 changes");
    await expect(dialog.getByRole("heading", { level: 2 })).toBeFocused();
    await expect(
      dialog.getByText("Learning › Willow Books → Learning › Willow Library"),
    ).toHaveCount(3);
    await expect(dialog.getByText("Recurring rule, future payments")).toBeVisible();
    await expect(dialog.getByText("Amounts stay the same.")).toBeVisible();
    assert.equal(saves.length, 0, "A preview saves nothing");
    const inset = await dialog
      .locator(".weekly-suggestion")
      .first()
      .evaluate((card) => {
        const [title, edge] = [card.querySelector("h4"), card].map((n) =>
          n.getBoundingClientRect(),
        );
        return title.left - edge.left;
      });
    assert.ok(inset >= 12, `A previewed change keeps clear of its card's edge: ${inset}`);
    await snap("change-set-preview");
    // Escape during a save, even twice, keeps the dialog for the save's refusal.
    let refuse;
    await page.route(
      "**/api/changes",
      async (route) => {
        await new Promise((resolve) => (refuse = resolve));
        await route.fulfill({ status: 409, json: { detail: "Fictional refusal" } });
      },
      { times: 1 },
    );
    expectInjectedHttp(page, base + "api/changes", 409);
    await dialog.getByRole("button", { name: "Save 3 changes" }).click();
    await expect.poll(() => !!refuse).toBe(true);
    for (let i = 0; i < 3; i++) {
      await page.keyboard.press("Escape");
      await expect(dialog).toBeVisible();
    }
    refuse();
    await expect(dialog.getByRole("alert")).toContainText("Fictional refusal");
    saves.length = 0;
    await dialog.getByRole("button", { name: "Preview changes" }).click();
    await dialog.getByRole("button", { name: "Save 3 changes" }).click();
    await expect(dialog).toHaveCount(0, { timeout: 120000 });
    await expect(list.getByText("3 records changed.")).toBeVisible();
    await expect(list.getByRole("button", { name: "Select", exact: true })).toBeFocused();
    assert.equal(saves.length, 1);
    await quiesce();
    await go("explorer/?month=2026-10&q=willow%20library");
    await expect(list.locator("tbody tr")).toHaveCount(2);
    record("change-set-explorer-category-with-its-rule");

    const card = page.getByRole("article", { name: "Review item" });
    await go("queue/?review_issue_id=" + seed.prepared);
    await expect(card.getByRole("heading", { name: "Review 2 changes" })).toBeVisible();
    await expect(card.getByRole("region", { name: "Cedar savings interest" })).toBeVisible();
    await expect(
      card.getByRole("region", { name: "Cedar savings confirmed balance" }),
    ).toContainText("Balance check");
    await overflow("Review changes together");
    await snap("change-set-review");
    await card.getByRole("button", { name: "Approve and save both" }).click();
    await expect(card).toContainText("1 finding closed", { timeout: 120000 });
    assert.equal(saves.at(-1).issue, seed.prepared);
    record("change-set-review-moves-interest-and-balance-check");

    await quiesce();
    await go("queue/?review_issue_id=" + seed.unprepared);
    await card.getByRole("button", { name: "Change together" }).click();
    await expect(dialog.getByRole("heading")).toHaveText("Change 1 entry");
    await dialog.getByLabel("Date", { exact: true }).fill("2026-10-01");
    const linked = dialog.getByLabel(/Also move a balance check/);
    await linked.uncheck();
    expectInjectedHttp(page, base + "api/changes/preview", 409);
    await dialog.getByRole("button", { name: "Preview changes" }).click();
    await expect(dialog.getByRole("alert")).toContainText("Cedar Savings was confirmed");
    await snap("change-set-refused");
    await linked.check();
    await dialog.getByRole("button", { name: "Preview changes" }).click();
    await dialog.getByRole("button", { name: "Save 2 changes" }).click();
    await expect(card).toContainText("1 finding closed", { timeout: 120000 });
    const queue = await (
      await page.request.get(base + "api/drafts?include_added=true&include_review=true")
    ).json();
    const open = new Set(queue.review.items.map((item) => item.id));
    assert.ok(!open.has(seed.prepared) && !open.has(seed.unprepared));
    record("change-set-review-without-a-prepared-fix");
  } finally {
    page.off("request", count);
    await quiesce();
    await control("reset-review", {});
  }
}
