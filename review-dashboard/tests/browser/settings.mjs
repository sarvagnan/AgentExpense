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
  let selected = null;
  const choices = ["North", "South", "East", "West"].map((model, index) => ({
    index,
    model,
    adapter: "fixture",
    effort: "medium",
    reviewAllowed: index !== 3,
    addAllowed: true,
  }));
  const route = async (r) => {
    const body = r.request().postDataJSON();
    if (body.action === "view")
      return r.fulfill({
        json: { agents: choices.slice(0, 2), choices, selected, profileVersion: "fixture" },
      });
    if (
      body.action !== "agents" ||
      !body.confirm ||
      body.profileVersion !== "fixture" ||
      body.add !== 0 ||
      body.review !== 2
    )
      return r.fulfill({ status: 400, json: { detail: "Unexpected profile change" } });
    selected = [body.add, body.review];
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
        json: { ...(await response.json()), state: "ready", isolation_warning: warning },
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
    await expect(editor.getByLabel("Add model").locator("option")).toHaveCount(4);
    await select.selectOption("2");
    await editor.getByRole("button", { name: "Preview" }).click();
    await expect(editor.locator(".settings-inset")).toContainText("South");
    await expect(editor.locator(".settings-inset")).toContainText("East");
    await expect(editor.locator(".settings-inset")).toContainText("model quota");
    await editor.getByRole("button", { name: "Confirm changes" }).click();
    await expect(editor.getByText(/Waiting for restart/)).toContainText("East");
    await expect(editor.locator(".model-card").last().locator(".model-heading")).toContainText(
      "South",
    );
    await snap("owner-pending-restart");
    await page.getByRole("button", { name: "Back to Explorer" }).click();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page).toHaveURL(original);
  } finally {
    await page.unroute(path, route);
    await page.unroute(agentPath, status);
  }
}
