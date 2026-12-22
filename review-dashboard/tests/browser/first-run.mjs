import assert from "node:assert/strict";
import { hold as holdResponse } from "./held.mjs";

// The first-run screens (step 9-2) on a fresh template copy of each persona's ledger,
// in its own currency and locale. Both paths save through real locked, verified
// commits; the persona's files are restored afterwards.
// Hold real responses, rather than depending on one engine being slower.
const hold = (page, pattern, method) => holdResponse(page, pattern, { method, limit: 60000 });

export async function runFirstRun({
  page,
  base,
  persona,
  width,
  expect,
  control,
  overflow,
  snap: capture = async () => {},
  record,
  quiesce,
}) {
  await page.addInitScript(() => {
    window.__setupInputEvents = [];
    document.addEventListener(
      "input",
      (event) => {
        if (event.target.matches("input,textarea"))
          window.__setupInputEvents.push({
            id: event.target.id,
            label: event.target.closest("label")?.textContent?.trim(),
            value: event.target.value,
            trusted: event.isTrusted,
          });
      },
      true,
    );
  });
  const fillChecked = async (field, value) => {
    const before = await field.evaluate(
      (node) => (node.dataset.inputEvents = String(Number(node.dataset.inputEvents || 0))),
    );
    await field.evaluate((node) => {
      if (!node.dataset.counting) {
        node.dataset.counting = "yes";
        node.addEventListener(
          "input",
          () => (node.dataset.inputEvents = String(Number(node.dataset.inputEvents || 0) + 1)),
        );
      }
    });
    await field.fill(value);
    const count = await field.evaluate((node) => Number(node.dataset.inputEvents));
    console.log(
      "FILL_CHECK " +
        JSON.stringify({
          persona,
          engine: page.context().browser().browserType().name(),
          width,
          value,
          inputEventsBefore: Number(before),
          inputEventsAfter: count,
        }),
    );
    assert.ok(
      count > Number(before),
      "Each fill dispatches an input event before the value assertion",
    );
    await expect(field).toHaveValue(value);
  };
  // Each capture starts at the top of the page; tall screens also get a full-page companion.
  const snap = async (state) => {
    await page.evaluate(() => {
      document.activeElement?.blur?.();
      window.scrollTo(0, 0);
    });
    await capture(state);
  };
  const get = async (path) => {
    const r = await fetch(base + "api/" + path);
    assert.ok(r.ok, await r.clone().text());
    return r.json();
  };
  const heading = (name) => page.locator(".setup-content h1").filter({ hasText: name });
  const open = async (path = "add/") => {
    await page.goto(base + path);
    await expect(page.locator(".setup-content h1")).toBeVisible({ timeout: 30000 });
  };
  const names = { asha: "Asha Rao", jordan: "Jordan Lee", sam: "Sam Okafor", empty: "Jordan Lee" };
  const errors = page.locator(".setup-content [role=alert]");
  await quiesce();
  try {
    // ---- Start from today ----
    const fresh = await control("first-run", {});
    assert.equal(fresh.data_stale, false, fresh.refresh_error);
    const manifest = await get("setup");
    assert.deepEqual(manifest, { fresh: true, accounts: [] });
    await open();
    const currency = await page.locator("#setup-currency").inputValue(),
      foreign = currency === "EUR" ? "GBP" : "EUR";
    await expect(heading("A little about you")).toBeVisible();
    const name = page.locator("#setup-name"),
      next = page.getByRole("button", { name: "Continue", exact: true });
    await expect(name).toHaveValue("New ledger");
    await fillChecked(name, "");
    await expect(next).toBeDisabled();
    await page.evaluate(() => {
      document.activeElement?.blur?.();
      window.scrollTo(0, 0);
    });
    await overflow("first-about");
    await snap("first-about");
    await fillChecked(name, "   ");
    await expect(next).toBeDisabled();
    await fillChecked(name, names[persona]);
    await expect(next).toBeEnabled();
    await control("data-refresh", { mode: "hold" });
    const about = page.waitForResponse(
      (r) => r.url().endsWith("/api/setup/about") && r.request().method() === "POST",
    );
    await name.press("Enter");
    assert.equal((await about).status(), 200);
    await expect(heading("How would you like to start?")).toBeFocused();
    assert.equal((await get("setup")).fresh, true);
    await page.evaluate(() => window.scrollTo(0, 0));
    await overflow("first-start");
    await snap("first-start");
    record("first run: About you needs a name, saves name and currency in one verified commit");
    // Back returns to About with the saved name; Continue without changes saves nothing.
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await expect(name).toHaveValue(names[persona]);
    let aboutWrites = 0;
    const countAbout = (request) => {
      if (request.url().endsWith("/api/setup/about")) aboutWrites++;
    };
    page.on("request", countAbout);
    await next.click();
    await expect(heading("How would you like to start?")).toBeVisible();
    page.off("request", countAbout);
    assert.equal(aboutWrites, 0);
    assert.equal((await control("data-refresh", { mode: "status" })).held, true);
    await control("data-refresh", { mode: "release" });
    await control("data-refresh", { mode: "wait" });
    await page.getByRole("button", { name: /^Start from today/ }).click();
    await expect(heading("Your accounts, as of today")).toBeFocused();
    const rows = page.locator(".setup-account");
    const fill = async (index, kind, label, balance) => {
      const row = rows.nth(index);
      await row.getByLabel("Kind").selectOption(kind);
      await fillChecked(row.getByLabel("Account name"), label);
      await fillChecked(row.locator(".account-balance"), balance);
    };
    const finishSetup = page.getByRole("button", { name: "Finish setup", exact: true });
    await expect(rows).toHaveCount(1);
    await expect(finishSetup).toBeDisabled();
    await expect(page.locator("#setup-finish-hint")).toHaveText(
      "Enter a name and balance for every account.",
    );
    await fill(0, "bank", "Alder Checking", "1840.25");
    await page.getByRole("button", { name: "Add account", exact: true }).click();
    await expect(rows.nth(1).getByLabel("Account name")).toBeFocused();
    await fill(1, "bank", "Meadow Savings", "4650.00");
    await page.getByRole("button", { name: "Add account", exact: true }).click();
    await fill(2, "card", "Lumen Card", "337.50");
    await expect(rows.nth(2).locator(".field-label").nth(2)).toHaveText("Amount owed");
    await expect(rows.nth(2).locator(".kind-hint")).toHaveText(
      "Include charges not yet billed, not just your last statement balance.",
    );
    await expect(rows.nth(0).locator(".kind-hint")).toHaveCount(0);
    const locale = { asha: "en-IN", jordan: "en-US", sam: "en-GB", empty: "en-US" }[persona];
    const money = (value, code) =>
      new Intl.NumberFormat(locale, {
        style: "currency",
        currency: code,
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      }).format(value);
    await expect(rows.nth(0).locator(".opening-unit span")).toContainText("1,840.25");
    // Grade A-2: Remove sits in the fields row (no line of its own), and a whole balance gains its decimals on leaving the field.
    const remove = await rows.nth(1).evaluate((row) => {
      const button = row.querySelector(".account-remove").getBoundingClientRect(),
        fields = row.querySelector(".account-fields").getBoundingClientRect(),
        line = row.querySelector(".opening-line").getBoundingClientRect();
      return {
        inside: button.top >= fields.top - 1 && button.bottom <= fields.bottom + 1,
        lineHeight: line.height,
      };
    });
    assert.ok(remove.inside, "Remove sits within the account fields");
    assert.ok(
      remove.lineHeight <= 24,
      `The opening line holds only its text (${remove.lineHeight})`,
    );
    await fillChecked(rows.nth(1).locator(".account-balance"), "4650");
    await rows.nth(1).locator(".account-balance").blur();
    await expect(rows.nth(1).locator(".account-balance")).toHaveValue(
      currency === "JPY" ? "4650" : "4650.00",
    );
    for (let i = 0; i < 3; i++)
      await expect(rows.nth(i).locator(".account-currency")).toHaveValue(currency);
    await expect(finishSetup).toBeEnabled();
    await page.evaluate(() => {
      document.activeElement?.blur?.();
      window.scrollTo(0, 0);
    });
    await overflow("first-accounts");
    await snap("first-accounts");
    // Invalid amounts, duplicate names and an unnamed row block Finish with a reason.
    await fillChecked(rows.nth(0).locator(".account-balance"), "12.345");
    await expect(rows.nth(0).locator(".setup-error")).toContainText("decimal places");
    await expect(finishSetup).toBeDisabled();
    await fillChecked(rows.nth(0).locator(".account-balance"), "1840.25");
    await fillChecked(rows.nth(1).getByLabel("Account name"), "alder checking");
    await expect(rows.nth(1).locator(".setup-error")).toContainText(
      "Another account has this name",
    );
    await expect(finishSetup).toBeDisabled();
    await fillChecked(rows.nth(1).getByLabel("Account name"), "Meadow Savings");
    await expect(finishSetup).toBeEnabled();
    // More kinds: a Person row explains what its balance means, then is removed.
    await page.getByRole("button", { name: "Add account", exact: true }).click();
    await fill(3, "person", "Casey Morgan", "75");
    await expect(rows.nth(3).locator(".kind-hint")).toContainText(
      "Money owed between you and someone.",
    );
    await expect(
      rows.nth(3).getByLabel("Kind").locator('optgroup[label="More"] option'),
    ).toHaveText(["Investment", "Person"]);
    await expect(page.locator(".setup-more-kinds")).toHaveText(
      "More kinds: Investment · Person — money owed between you and someone.",
    );
    await page.evaluate(() => {
      document.activeElement?.blur?.();
      window.scrollTo(0, 0);
    });
    await overflow("first-accounts-more");
    await snap("first-accounts-more");
    await rows.nth(3).getByRole("button", { name: "Remove Casey Morgan" }).click();
    await expect(rows).toHaveCount(3);
    // A second currency on one account; the others keep the main currency.
    await rows.nth(1).locator(".account-currency").selectOption(foreign);
    await expect(rows.nth(1).locator(".opening-unit span")).toHaveText(await money(4650, foreign));
    await expect(rows.nth(0).locator(".account-currency")).toHaveValue(currency);
    await overflow("first-accounts-mixed");
    await snap("first-accounts-mixed");
    record(
      "first run: opening-balance rows, card amount owed, More kinds, second currency, validation",
    );
    // Timing: Finish held in flight. A disabled second click sends nothing; Back
    // and fields remain available. An unchanged completion lands on Add.
    let openings = 0;
    const countOpenings = (request) => {
      if (request.url().endsWith("/api/setup/opening")) openings++;
    };
    page.on("request", countOpenings);
    await control("data-refresh", { mode: "hold" });
    const held = await hold(page, base + "api/setup/opening", "POST");
    try {
      await finishSetup.click();
      await held.ready;
      const saving = page.getByRole("button", { name: "Saving…", exact: true });
      await expect(saving).toBeDisabled();
      await saving.click({ force: true });
      await expect(page.getByRole("button", { name: "Back", exact: true })).toBeEnabled();
      await expect(rows.nth(0).locator(".account-balance")).toBeEnabled();
      await expect(errors).toHaveCount(0);
    } finally {
      await held.release();
    }
    await expect(page.locator(".content h1")).toHaveText("Add", { timeout: 60000 });
    page.off("request", countOpenings);
    assert.equal(openings, 1, "Finish sends one request");
    await expect(page).toHaveURL(/\/add\/$/);
    const notice = page.locator(".first-run-done");
    await expect(notice).toContainText("You’re ready to start.");
    await expect(notice).toContainText("Your opening balances are in Accounts.");
    await expect(page.locator(".page-heading p")).toHaveText(
      "Your ledger is ready. Add your first expense.",
    );
    await expect(page.locator(".content h1")).toBeFocused();
    await page.evaluate(() => window.scrollTo(0, 0));
    await overflow("first-done-today");
    await snap("first-done-today");
    const setup = await get("setup");
    assert.equal(setup.fresh, false);
    assert.deepEqual(setup.accounts.sort(), [
      "Assets:Bank:Alder Checking",
      "Assets:Bank:Meadow Savings",
      "Liabilities:Credit Cards:Lumen Card",
    ]);
    // The confirmation belongs to this first visit; Accounts holds the balances.
    await notice.getByRole("link", { name: "Accounts" }).click();
    await expect(page.locator(".content h1").first()).toBeVisible();
    await expect(page.locator(".setup-content")).toHaveCount(0);
    assert.equal((await control("data-refresh", { mode: "status" })).held, true);
    await control("data-refresh", { mode: "release" });
    await control("data-refresh", { mode: "wait" });
    await page.goBack();
    await expect(page.locator(".content h1")).toHaveText("Add");
    await expect(page.locator(".first-run-done")).toHaveCount(0);
    record(
      "first run: Start from today saves accounts and opening balances once, even with Finish held in flight",
    );

    console.log(
      "FIRST_RUN_INPUT_EVENTS " +
        JSON.stringify({
          persona,
          width,
          events: await page.evaluate(() => window.__setupInputEvents),
        }),
    );
  } finally {
    await control("data-refresh", { mode: "release" });
    await control("data-refresh", { mode: "wait" });
    await quiesce();
    const restored = await control("first-run", { restore: true });
    assert.equal(restored.data_stale, false, restored.refresh_error);
  }
}
