import { expectInjectedHttp } from "./expected-errors.mjs";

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
  quiesce,
  resetDrafts,
}) {
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  await control("rules", {});
  await go("forecast/");
  const matches = page.locator(".forecast-matches");
  const offer = matches.locator(":scope > div").filter({ hasText: "Fern rent · due" });
  await expect(offer).toContainText("Could be Fern rent");
  await expect(offer.getByRole("button", { name: "Check payment" })).toBeEnabled();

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
  const rule = page.getByRole("article", { name: "Fern rent", exact: true });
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
}
