import assert from "node:assert/strict";
import { ruleOperation } from "./idle.mjs";

/** Skip an overdue payment on its card and in the Forecast list, and undo it after a reload. */
export async function checkSkips({
  page,
  expect,
  go,
  get,
  reload,
  snap,
  record,
  stage,
  overflow,
  locale,
}) {
  const name = "Iris cover";
  const day = (year, month) =>
    new Intl.DateTimeFormat(locale, { day: "numeric", month: "long" }).format(
      new Date(year, month - 1, 1, 12),
    );
  const [november, december] = [day(2026, 11), day(2026, 12)];
  const offer = `Not paid on ${november}? Skip it and wait for ${december}.`;
  const skipped = `Skipped ${november}. Next due ${december}.`;
  const saved = (button) => ruleOperation(page, button, 180000);
  const button = (within, label) => within.getByRole("button", { name: label, exact: true });
  const card = page.getByRole("article", { name, exact: true });
  const order = () => page.locator(".rules-list h2").allTextContents();
  const audits = async () =>
    (await stage.audit())
      .filter((row) => ["skipped", "unskipped"].includes(row.rule_action))
      .map((row) => row.rule_action);
  const entries = async () => (await get("rules")).rules.find((r) => r.description === name);

  await expect(card).toContainText(offer);
  await expect(card.locator(".rule-actions button").first()).toHaveText("Skip this due date");
  // A later date is offered last, and a stale rule or one that is not active has no offer.
  await expect(
    page
      .getByRole("article", { name: "Birch rent", exact: true })
      .locator(".rule-actions button")
      .last(),
  ).toHaveText("Skip this due date");
  for (const other of ["Fern rent", "Juniper ended"])
    await expect(
      button(page.getByRole("article", { name: other, exact: true }), "Skip this due date"),
    ).toHaveCount(0);
  await snap("rules-skip-offer");
  const places = await order();
  await saved(button(card, "Skip this due date"));
  await expect(card).toContainText(skipped);
  await expect(card.locator(".rule-status")).toHaveText("On track");
  await expect(card).toContainText("No payment recorded");
  assert.deepEqual(await order(), places, "The skipped rule keeps its place");
  await snap("rules-skipped");
  await overflow("Rules after a skip");
  await reload();
  await expect(card).toContainText(skipped);
  await saved(button(card, "Undo"));
  await expect(card).toContainText(offer);
  await expect(card.locator(".rule-status")).toHaveText("Overdue");
  assert.equal((await entries()).date, "2026-11-01");
  assert.deepEqual(await audits(), ["skipped", "unskipped"]);
  record("Skip this due date on an overdue rule, its words, reload and Undo");

  await go("forecast/");
  const row = page.locator(".forecast-items li").filter({ hasText: name });
  const total = page.locator(".forecast-month .summary-total").first();
  await expect(row).toContainText(offer);
  const before = await total.textContent();
  await snap("forecast-skip-offer");
  await saved(button(row, "Skip this due date"));
  await expect(row).toContainText(skipped);
  await expect(row).toHaveCount(1);
  await expect(row.locator(".num")).toHaveCount(0);
  await expect(total).not.toHaveText(before);
  await snap("forecast-skipped");
  await overflow("Forecast after a skip");
  await reload();
  await expect(row).toContainText(skipped);
  await saved(button(row, "Undo"));
  await expect(row).toContainText(offer);
  await expect(total).toHaveText(before);
  record("Skip and Undo in the Forecast list, with the amount out of the month and back");
  await go("forecast/?section=rules");
  await expect(card).toBeVisible();
}
