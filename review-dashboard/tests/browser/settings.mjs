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
    effort: "medium",
    reviewAllowed: index !== 3,
    addAllowed: true,
  }));
  choices.push(
    { ...choices[2], index: 4, effort: "high" },
    { ...choices[3], index: 5, effort: "low" },
  );
  let refreshed = false,
    loaded = false;
  const route = async (r) => {
    const body = r.request().postDataJSON();
    if (body.models === "load") loaded = true;
    if (body.models === "refresh") {
      refreshed = true;
      choices.push({ ...choices[0], model: "New model", adapter: "another", index: 6 });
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
    if (
      body.action !== "agents" ||
      !body.confirm ||
      body.profileVersion !== "fixture" ||
      body.add !== 0 ||
      body.review !== 4 ||
      JSON.stringify(body.reviewFallbacks) !== "[1,0]" ||
      JSON.stringify(body.addFallbacks) !== "[5]"
    )
      return r.fulfill({ status: 400, json: { detail: "Unexpected profile change" } });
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
    await expect(select.locator('optgroup[label="another"] option')).toHaveText("New model");
    await expect(editor.getByText(/Couldn’t refresh fixture/)).toHaveCount(0);
    if (!refreshed) throw Error("Model discovery was not refreshed");
    await select.selectOption("2");
    const effort = editor.getByLabel("Review reasoning effort");
    await expect(effort.locator("option")).toHaveText(["medium", "high"]);
    await effort.selectOption("4");
    await expect(editor.getByRole("button", { name: "Refresh models" })).toBeDisabled();
    const add = editor.getByLabel("Add fallback"),
      review = editor.getByLabel("Review fallback");
    await expect(review.locator("option")).toHaveCount(4);
    await add.selectOption("1");
    await editor.getByRole("button", { name: "Remove South" }).click();
    await add.selectOption("3");
    await editor.getByLabel("Add West reasoning effort").selectOption("5");
    await review.selectOption("0");
    await review.selectOption("1");
    await editor.getByRole("button", { name: "Move South up" }).click();
    await expect(editor.locator(".fallback-row").nth(1)).toContainText("South");
    await snap("owner-fallbacks");
    await editor.getByRole("button", { name: "Preview" }).click();
    await expect(editor.locator(".settings-inset")).toContainText("South");
    await expect(editor.locator(".settings-inset")).toContainText("East");
    await expect(editor.locator(".settings-inset")).toContainText("model quota");
    await expect(editor.locator(".settings-inset")).toContainText("private ledger context");
    await editor.getByRole("button", { name: "Save and apply" }).click();
    await expect(editor.getByText(/Saved and applied/)).toBeVisible();
    await expect(editor.getByText(/restart/i)).toHaveCount(0);
    await expect(editor.getByText("Review is using North")).toHaveCount(0);
    await expect(editor.locator(".model-card").last().locator(".model-heading")).toContainText(
      "East",
    );
    await snap("owner-applied-models");
    await page.getByRole("button", { name: "Back to Explorer" }).click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page).toHaveURL(original);
  } finally {
    await page.unroute(path, route);
    await page.unroute(agentPath, status);
  }
}
