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
