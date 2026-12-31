import assert from "node:assert/strict";
import { checkUnsettledText, typeFullPath } from "./account-picker.mjs";
import { forward, fullBodyRequestHeaders, replacementHeaders } from "./held.mjs";

export async function settingsArea(page, area) {
  const nav = page.locator("#settings-navigation");
  if (await nav.isHidden()) await page.locator(".settings-menu").click();
  await nav.locator('[data-section="' + area + '"]').click();
}
export async function openPanel(page, area = "ledger") {
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.locator("#settings-navigation").waitFor();
  if (area !== "ledger" || page.viewportSize().width <= 760) await settingsArea(page, area);
}

async function homeTimeZone({ page, base, expect, snap }) {
  const zone = page.getByRole("combobox", { name: "Home time zone" });
  let before = "";
  for (const next of ["Asia/Tokyo", ""]) {
    await openPanel(page);
    await expect(zone).toHaveValue(before);
    // Opening a section moves the focus to its first field, a moment later on a phone.
    if (page.viewportSize().width <= 760)
      await expect(page.locator("#settings-name")).toBeFocused();
    await zone.focus();
    await page.keyboard.type(next || "Same");
    await expect(zone).toHaveValue(next);
    await zone.scrollIntoViewIfNeeded();
    await snap("settings-time-zone-" + (next ? "set" : "server"));
    const saved = page.waitForResponse((res) => res.url().endsWith("/api/settings/time-zone"));
    await page.keyboard.press("Tab");
    await page.getByRole("button", { name: "Save changes", exact: true }).press("Enter");
    assert.equal((await saved).status(), 200, await (await saved).text());
    await expect(page.getByRole("dialog")).toHaveCount(0, { timeout: 30000 });
    const settings = await (await page.request.get(base + "api/settings")).json();
    assert.equal(settings.timeZone, next || null);
    before = next;
  }
}

export async function runOwnerSettings({ page, base, persona, expect, go, snap, record }) {
  await go("explorer/");
  await homeTimeZone({ page, base, expect, snap });
  record("The home time zone saves, and goes back to the server’s");
  await openPanel(page);
  const form = page.locator(".owner-settings");
  const nav = page.locator("#settings-navigation");
  if (await nav.isHidden()) await page.locator(".settings-menu").click();
  await expect(nav.locator("button[data-section]")).toHaveCount(12);
  const search = nav.getByRole("searchbox");
  await search.fill("trash");
  await expect(nav.locator("[data-section]")).toHaveCount(1);
  await search.press("Enter");
  await expect(page.getByLabel("Keep in Trash", { exact: true })).toBeEnabled();
  const settings = page.getByRole("dialog", { name: "Settings", exact: true });
  const position = () =>
    settings.evaluate((node) => {
      const { top, bottom } = node.getBoundingClientRect();
      return { top, bottom };
    });
  const limitsPosition = await position();
  await settingsArea(page, "ledger");
  const name = page.locator("#settings-name");
  await expect(name).toBeVisible();
  assert.deepEqual(limitsPosition, await position(), "Time limits fills the same Settings page");
  await name.fill("Unsaved name");
  await settingsArea(page, "agents");
  await page.getByText("Keep editing", { exact: true }).click();
  await expect(name).toHaveValue("Unsaved name");
  await expect(page.locator("#setting-heading")).toBeFocused();
  await settingsArea(page, "agents");
  await page.locator(".settings-guard").getByText("Discard changes").click();
  await expect(form.locator(".model-card")).toHaveCount(2);
  await expect(page.locator(".settings-tasks")).toHaveCount(0);
  const tasks = {
    ledger: ["locale"],
    agents: [],
    instructions: ["history"],
    account: ["create", "category", "opening"],
    reader: [],
    exclude: ["backfill", "catch-up"],
    investments: ["fund", "price", "refresh"],
    extension: ["fuel"],
    diagnostics: ["journal"],
    system: [],
  };
  const selectTask = async (area) => {
    const [id] = Object.entries(tasks).find(
      ([nameKey, sub]) => nameKey === area || sub.includes(area),
    );
    await settingsArea(page, id);
    if (id !== area) await page.locator('[data-task="' + area + '"]').click();
  };
  for (const area of Object.entries(tasks)
    .flatMap(([id, sub]) => [id].concat(sub))
    .filter((id) => id !== "ledger")) {
    await selectTask(area);
    await expect(form.locator("fieldset")).toBeVisible();
    assert.ok(
      await form.evaluate(
        (el) =>
          el.scrollWidth <= el.clientWidth + 1 &&
          el.querySelector(".settings-body").scrollWidth <=
            el.querySelector(".settings-body").clientWidth + 1,
      ),
      area + " overflows Settings",
    );
    await snap("owner-" + area);
  }
  if (persona === "asha") {
    await selectTask("exclude");
    const filter = form.getByRole("searchbox", { name: "Filter categories" });
    await filter.fill("groceries");
    const box = form.getByRole("checkbox", { name: "Groceries", exact: true });
    await box.check();
    await filter.fill("no account matches these words");
    await expect(box).toBeHidden();
    await filter.clear();
    await expect(box).toBeChecked();
    await box.uncheck();
    await settingsArea(page, "account");
    await page.locator(".settings-guard").getByText("Discard changes").click();
    await page.locator('[data-task="create"]').click();
    await form.locator('select[name="kind"]').selectOption({ label: "Category" });
    await form.getByLabel("Name", { exact: true }).fill("Spring picnic");
    await form.getByLabel("Inside", { exact: true }).fill("Expenses:Food");
    await expect(form.locator('input[name="account"]')).toHaveValue("Expenses:Food:Spring picnic");
    await form.getByRole("button", { name: "Preview", exact: true }).click();
    await expect(form.getByLabel("Name", { exact: true })).toBeDisabled();
    await expect(form.getByRole("button", { name: "Confirm changes" })).toBeVisible();
    await settingsArea(page, "ledger");
    await page.locator(".settings-guard").getByText("Discard changes").click();
    record("Category creation previews its parent and filtering preserves checked settings");
  }
  await selectTask("locale");
  const field = form.locator('input[name="locale"]');
  const before = await field.inputValue();
  const next = before === "en-GB" ? "en-US" : "en-GB";
  await field.fill(next);
  await form.getByRole("button", { name: "Preview" }).click();
  await expect(field).toBeDisabled();
  await form.getByRole("button", { name: "Edit", exact: true }).click();
  await expect(field).toHaveValue(next);
  for (const value of [next, before]) {
    await field.fill(value);
    await form.getByRole("button", { name: "Preview" }).click();
    const saved = page.waitForResponse(
      (res) =>
        res.url().endsWith("/api/settings/owner") &&
        res.request().postDataJSON()?.action === "locale",
    );
    await form.getByRole("button", { name: "Confirm changes" }).click();
    const result = await saved;
    assert.ok(result.ok(), await result.text());
    await expect(field).toBeEnabled();
    await form.getByRole("button", { name: "Reload", exact: true }).click();
    await expect(field).toBeEnabled();
    await expect(field).toHaveValue(value);
  }
  await selectTask("extension");
  await form.getByRole("button", { name: "Preview fuel setup" }).click();
  await expect(form.getByText(/Entries needing an empty fuel group/)).toBeVisible();
  await settingsArea(page, "ledger");
  await expect(page.locator("#settings-name")).toBeVisible();
  // The new page takes the focus one frame after it appears, and would take Enter with it.
  await expect(page.locator("#setting-heading")).toBeFocused();
  if (await nav.isHidden()) await page.locator(".settings-menu").click();
  await search.fill("starting balances");
  await search.press("Enter");
  await expect(page.locator('[data-task="opening"]')).toHaveAttribute("aria-current", "page");
  await settingsArea(page, "account");
  if (persona === "asha") {
    const picker = form.getByRole("combobox", { name: "Account", exact: true });
    await picker.click();
    const choices = form.getByRole("listbox");
    await choices.getByRole("option", { name: /^Accounts \(/ }).click();
    const original = await picker.getAttribute("title");
    const other = choices
      .locator("[data-account]:not([data-account=" + JSON.stringify(original) + "])")
      .first();
    await other.click();
    await expect(picker).not.toHaveAttribute("title", original);
    await expect(form.getByRole("button", { name: "Reload" })).toBeVisible();
    await checkUnsettledText({
      field: picker,
      expect,
      save: form.getByRole("button", { name: "Preview", exact: true }),
    });
    await typeFullPath({ field: picker, expect, path: original });
    // Unsettled text stays correctable after the details below it change.
    await picker.fill("Zinnia nowhere");
    await form.getByLabel("Display name").fill("Fixture account");
    await expect(picker).toHaveValue("Zinnia nowhere");
    await picker.press("Escape");
    await expect(picker).toHaveAttribute("title", original);
    await expect(picker).toBeDisabled();
    await page.locator('[data-task="currency"]').click();
    await page.locator(".settings-guard").getByText("Discard changes").click();
  } else await page.locator('[data-task="currency"]').click();
  if (persona !== "empty") {
    await expect(page.locator(".account-details-facts").first()).toBeVisible();
    await expect(
      page.locator("[data-fixed-currency], [aria-labelledby=account-currency-label]"),
    ).toHaveCount(1);
  }
  await page.locator(".settings-return").click();
  if (persona !== "empty") await monthKeys(page, expect, go); // It has no earlier month.
  await modelSelection(page, expect, snap);
  record("Owner settings and reversible preview");
}

// The host approves profiles. Exercise the browser boundary with no provider calls.
export async function modelSelection(page, expect, snap) {
  const path = "**/api/settings/owner";
  let selected = null,
    fallbacks = {};
  const choices = ["North", "South", "East", "West"].map((model, index) => ({
    index,
    model,
    adapter: "fixture",
    effort: index === 3 ? "low" : "medium",
    reviewAllowed: index !== 3,
    addAllowed: true,
  }));
  choices.push(
    { ...choices[2], index: 4, effort: "high" },
    { ...choices[3], index: 5, effort: "medium" },
  );
  const saves = [];
  let refreshed = false,
    loaded = false;
  const route = async (r) => {
    const body = r.request().postDataJSON();
    if (body.models === "load") loaded = true;
    if (body.models === "refresh") {
      refreshed = true;
      choices.push({ ...choices[0], model: "maple/one", adapter: "pi", index: 6 });
    }
    if (body.action === "view")
      return r.fulfill({
        json: {
          agents: selected ? selected.map((i) => choices[i]) : choices.slice(0, 2),
          choices,
          selected,
          fallbacks,
          discovery: true,
          unavailable: refreshed ? [] : ["fixture"],
          profileVersion: "fixture",
        },
      });
    saves.push(body);
    if (
      body.action !== "agents" ||
      !body.confirm ||
      body.profileVersion !== "fixture" ||
      body.add !== 0 ||
      ![4, 7].includes(body.review) ||
      JSON.stringify(body.addFallbacks) !== "[3]"
    )
      return r.fulfill({ status: 400, json: { detail: "Unexpected profile change" } });
    if (!selected) {
      choices.push(
        { ...choices[6], model: "maple/two", index: 7 },
        { ...choices[6], model: "oak/one", index: 8 },
      );
    }
    selected = [body.add, body.review];
    fallbacks = { add: body.addFallbacks, review: body.reviewFallbacks };
    return r.fulfill({ json: {} });
  };
  const original = page.url();
  const warning = "Fixture agent runs without full isolation.";
  const agentPath = "**/api/agent-status";
  const status = forward(
    page,
    async (response, r) => {
      await r.fulfill({
        response,
        headers: replacementHeaders(response.headers()),
        json: {
          ...(await response.json()),
          state: "ready",
          isolation_warning: warning,
          reviewer: {
            state: "ready",
            routing: selected
              ? [{ ...choices[2], active: true, state: "ready" }]
              : [
                  { ...choices[1], until: "2030-04-03T14:00:00Z" },
                  { ...choices[0], active: true, state: "ready" },
                ],
          },
        },
      });
    },
    { fetch: (request) => ({ headers: fullBodyRequestHeaders(request.headers()) }) },
  );
  await page.route(agentPath, status);
  await page.route(path, route);
  try {
    await page.reload({ waitUntil: "domcontentloaded" });
    await openPanel(page, "agents");
    const editor = page.locator(".owner-settings");
    const select = editor.getByLabel("Review model");
    await expect(editor.getByText(warning)).toBeVisible();
    await expect(select.locator("option")).toHaveCount(3);
    if (!loaded) throw Error("Model list missing on initial visit");
    await expect(editor.getByText(/Couldn’t refresh fixture/)).toBeVisible();
    await expect(editor.getByLabel("Add model").locator("option")).toHaveCount(4);
    await expect(editor.getByText("Review is using North")).toBeVisible();
    await editor.getByRole("button", { name: "Refresh models" }).click();
    await expect(select.locator("optgroup")).toHaveCount(2);
    await expect(select.locator('optgroup[label="Pi"] option')).toHaveText("maple/one");
    await expect(editor.getByText(/Couldn’t refresh fixture/)).toHaveCount(0);
    if (!refreshed) throw Error("Model discovery was not refreshed");
    // West is listed low first. Switching away from a high-effort model and
    // adding a fallback must both pick medium, with one option per model.
    const addModel = editor.getByLabel("Add model");
    const addEffort = editor.getByLabel("Add reasoning effort");
    await expect(addModel.locator("option")).toHaveText([
      "North",
      "South",
      "East",
      "West",
      "maple/one",
    ]);
    await addModel.selectOption({ label: "East" });
    await addEffort.selectOption({ label: "High" });
    await expect(addModel.locator("option:checked")).toHaveText("East");
    await addModel.selectOption({ label: "West" });
    await expect(addEffort.locator("option")).toHaveText(["Low", "Medium"]);
    await expect(addEffort.locator("option:checked")).toHaveText("Medium");
    await addEffort.selectOption({ label: "Low" });
    await select.selectOption("2");
    const effort = editor.getByLabel("Review reasoning effort");
    await expect(effort.locator("option")).toHaveText(["Medium", "High"]);
    await effort.selectOption("4");
    await expect(editor.getByRole("button", { name: "Refresh models" })).toBeDisabled();
    const add = editor.getByLabel("Add fallback"),
      review = editor.getByLabel("Review fallback");
    await expect(review.locator("option")).toHaveCount(4);
    await add.selectOption({ label: "East" });
    await expect(editor.getByLabel("Add East reasoning effort")).toHaveValue("2");
    await editor.getByRole("button", { name: "Remove East" }).click();
    await addModel.selectOption({ label: "North" });
    await expect(addEffort).toHaveCount(0);
    await add.selectOption("1");
    await editor.getByRole("button", { name: "Remove South" }).click();
    await add.selectOption({ label: "West" });
    const westEffort = editor.getByLabel("Add West reasoning effort");
    await expect(westEffort.locator("option:checked")).toHaveText("Medium");
    await westEffort.selectOption({ label: "Low" });
    await review.selectOption("0");
    await review.selectOption("1");
    await editor.getByRole("button", { name: "Move South up" }).click();
    await expect(editor.locator(".fallback-row").nth(1)).toContainText("South");
    await snap("owner-fallbacks");
    const save = editor.getByRole("button", { name: "Save and apply" });
    const allow = editor.getByRole("button", { name: "Allow and apply" });
    const prompt = editor.locator(".settings-inset");
    await expect(editor.getByRole("button", { name: "Preview" })).toHaveCount(0);
    await expect(editor.getByText(/uses model quota/)).toBeVisible();
    await save.click();
    await expect(editor.getByText(/Saved and applied/)).toBeVisible();
    expect(saves).toHaveLength(1);
    expect(saves[0]).toMatchObject({ review: 4, reviewFallbacks: [1, 0] });
    await expect(editor.getByText(/restart/i)).toHaveCount(0);
    await expect(editor.getByText("Review is using North")).toHaveCount(0);
    await expect(editor.locator(".model-card").last().locator(".model-heading")).toContainText(
      "East",
    );
    await expect(effort.locator("option:checked")).toHaveText("High");
    await expect(westEffort.locator("option:checked")).toHaveText("Low");
    await snap("owner-applied-models");
    // New fallback access must be explicit. Editing cancels without a request.
    await review.selectOption("6");
    await save.click();
    await expect(prompt).toContainText("Weekly review · Pi · maple");
    await expect(prompt).toContainText("saved answers");
    await expect(prompt).not.toContainText("Adding expenses");
    await snap("owner-provider-access");
    await editor.getByRole("button", { name: "Edit", exact: true }).click();
    await expect(prompt).toHaveCount(0);
    await save.click();
    await expect(allow).toBeVisible();
    expect(saves).toHaveLength(1);
    await allow.click();
    await expect(editor.getByText(/Saved and applied/)).toBeVisible();
    expect(saves[1]).toMatchObject({ review: 4, reviewFallbacks: [1, 0, 6] });

    // A model on a saved fallback's provider needs no second approval for this role.
    await select.selectOption("7");
    await save.click();
    await expect(editor.getByText(/Saved and applied/)).toBeVisible();
    expect(saves[2]).toMatchObject({ review: 7, reviewFallbacks: [1, 0, 6] });

    // The same adapter can reach different providers. Review does not approve Add.
    await select.selectOption("8");
    await add.selectOption("6");
    await save.click();
    await expect(prompt).toContainText("Weekly review · Pi · oak");
    await expect(prompt).toContainText("Adding expenses · Pi · maple");
    expect(saves).toHaveLength(3);
    await editor.getByRole("button", { name: "Edit", exact: true }).click();
    await editor.getByRole("button", { name: "Discard changes" }).click();
    await expect(select).toHaveValue("7");
    await page.getByRole("button", { name: "Back to Explorer" }).click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page).toHaveURL(original);
  } finally {
    await page.unroute(path, route);
    await page.unroute(agentPath, status);
  }
}

/** The [ and ] keys change the month until the owner turns them off in this browser. */
async function monthKeys(page, expect, go) {
  const month = () => new URL(page.url()).searchParams.get("month");
  const toggle = async (on) => {
    await openPanel(page);
    await page.getByRole("checkbox", { name: /Use the \[ and \] keys/ }).setChecked(on);
    await page.locator(".settings-return").click();
  };
  await go("explorer/?month=2026-10");
  await page.keyboard.press("[");
  await expect.poll(month).toBe("2026-09");
  await toggle(false);
  await page.reload();
  await expect(page.locator("h1").first()).toBeVisible();
  await page.keyboard.press("[");
  await page.waitForTimeout(300);
  expect(month()).toBe("2026-09");
  await toggle(true);
  await page.keyboard.press("]");
  await expect.poll(month).toBe("2026-10");
}
