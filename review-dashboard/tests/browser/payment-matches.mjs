import assert from "node:assert/strict";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { ruleOperation } from "./idle.mjs";
import { ruleRow } from "./rules-list.mjs";

export async function runPaymentMatches(tools) {
  if (tools.persona !== "asha") return;
  const { page } = tools;
  const size = page.viewportSize();
  if (size.width > 1280) await page.setViewportSize({ ...size, width: 1280 });
  try {
    await checkPaymentMatches(tools);
  } finally {
    await page.setViewportSize(size);
  }
}

async function checkPaymentMatches({
  page,
  base,
  persona,
  expect,
  control,
  go,
  overflow,
  record,
  snap,
  stage,
  quiesce,
  resetDrafts,
}) {
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  await control("rules", { nearPayment: true });
  await go("forecast/");
  const matches = page.locator(".forecast-matches");
  const offer = matches.locator(":scope > div").filter({ hasText: "Fern rent · due" });
  await expect(offer).toContainText("Could be Fern rent");
  await expect(offer.getByRole("button", { name: "Match saved payment" })).toBeEnabled();

  // None of the offered payments is it: the due date was not paid, so skip it from the card.
  const cover = matches.locator(":scope > div").filter({ hasText: "Iris cover" });
  const skip = cover.getByRole("button", { name: "Skip this due date" });
  await expect(cover).toContainText("Could be Iris renewal");
  await expect(cover).toContainText("Not paid on 1 November? Skip it and wait for 1 December.");
  // The other rule already has a payment for its due date, so it has no skip.
  await expect(offer.getByRole("button", { name: "Skip this due date" })).toHaveCount(0);
  await overflow("possible payments with three actions");
  await snap("forecast-match-actions");
  await ruleOperation(page, skip, 180000);
  const undoSkip = cover.getByRole("button", { name: "Undo" });
  await expect(cover).toContainText("Skipped 1 November. Next due 1 December.");
  await expect(cover).not.toContainText("Could be Iris renewal");
  await expect(undoSkip).toBeFocused();
  await overflow("possible payments after a skip");
  await snap("forecast-match-skipped");
  await ruleOperation(page, undoSkip, 180000);
  await expect(cover).toContainText("Could be Iris renewal");
  await expect(cover).toHaveCount(1);
  await expect(skip).toBeFocused();
  assert.deepEqual(
    (await stage.audit())
      .filter((row) => ["skipped", "unskipped"].includes(row.rule_action))
      .map((row) => row.rule_action),
    ["skipped", "unskipped"],
  );
  record("a due date skipped from its possible payment, with Undo in the same place");

  const variable = page.getByLabel("Include estimated variable spending");
  const spent = page.locator(".metric").filter({ hasText: "Variable spending so far" });
  await expect(spent.locator(".metric-value")).toHaveText(/\d/);
  const recorded = await spent.locator(".metric-value").innerText();
  const original = await offer.evaluate((row) => row.offsetTop);
  let release;
  await page.route(
    "**/api/payment-matches",
    async (route) => {
      await new Promise((resolve) => (release = resolve));
      await route.continue();
    },
    { times: 1 },
  );
  try {
    await offer.getByRole("button", { name: "Not this payment" }).click();
    await expect.poll(() => !!release).toBe(true);
    await variable.uncheck();
    await expect(variable).toBeFocused();
    await expect(offer).toContainText("Could be Fern rent");
    await expect.poll(() => offer.evaluate((row) => row.offsetTop)).toBe(original);
  } finally {
    release?.();
  }
  await expect(matches.getByRole("status")).toContainText(
    "won’t be suggested for “Fern rent” again",
  );
  await expect(offer).toHaveCount(0);
  await expect(variable).not.toBeChecked();
  await expect(spent.locator(".metric-value")).toHaveText(recorded);
  await overflow("dismissed payment and variable spending");
  // The person moved to the checkbox during the save, so Undo leaves the focus there.
  await expect(variable).toBeFocused();
  // Hold the reload: Undo brings the offer back from the save itself.
  let loaded;
  await page.route(
    "**/api/payment-matches",
    async (route) => {
      if (route.request().method() === "GET") await new Promise((resolve) => (loaded = resolve));
      await route.continue();
    },
    { times: 2 },
  );
  try {
    await matches.getByRole("button", { name: "Undo" }).press("Enter");
    await expect(offer).toContainText("Could be Fern rent");
    await expect(offer.getByRole("button", { name: "Not this payment" })).toBeFocused();
  } finally {
    await expect.poll(() => !!loaded).toBe(true);
    loaded();
  }
  await expect(offer).toContainText("Could be Fern rent");
  // A refused save says why and loads the current offers, so the next try works.
  await page.route(
    "**/api/payment-matches",
    (route) =>
      route.fulfill({ status: 409, json: { detail: "This payment or rule has changed." } }),
    { times: 1 },
  );
  expectInjectedHttp(page, base + "api/payment-matches", 409);
  const reloaded = page.waitForResponse(
    (r) => r.url().endsWith("/api/payment-matches") && r.request().method() === "GET",
  );
  await offer.getByRole("button", { name: "Not this payment" }).click();
  await expect(matches.getByRole("alert")).toContainText("has changed");
  await reloaded;
  await offer.getByRole("button", { name: "Not this payment" }).click();
  await expect(matches.getByRole("status")).toContainText(
    "won’t be suggested for “Fern rent” again",
  );
  await page.reload();
  await expect(spent).toBeVisible();
  await expect(offer).toHaveCount(0);

  await go("forecast/?section=rules");
  const rule = ruleRow(page, "Fern rent");
  // The payment no longer counts for the rule, so its due date can be skipped.
  await expect(rule).toContainText("Not paid on");
  await expect(rule.getByRole("button", { name: "Skip this due date" })).toBeEnabled();
  await rule.getByRole("button", { name: "Match saved payment" }).click();
  const dialog = page.getByRole("dialog", { name: "Match a saved payment" });
  const dismissed = dialog.getByRole("radio", {
    name: /Fern rent.*You said this isn’t the payment/,
  });
  await dismissed.check();
  await expect(dismissed).toBeChecked();
  record("payment dismissal, Undo, variable toggle during save and manual choice after reload");
  // A run of both widths continues on this ledger, so the persona's own rules come back.
  await quiesce();
  await control("reset-review", {});
}
