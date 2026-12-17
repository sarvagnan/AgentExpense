import { openPanel } from "./settings.mjs";
const available = {
  enabled: true,
  current: "0.1.0",
  latest: "0.2.0",
  checkedAt: "2026-11-01T06:00:00+00:00",
  failed: false,
  command: "make update",
};
const current = {
  enabled: true,
  current: "0.1.0",
  latest: null,
  checkedAt: "2026-11-01T06:00:00+00:00",
  failed: false,
  command: "make update",
};
const failed = {
  enabled: true,
  current: "0.1.0",
  latest: null,
  checkedAt: "2026-11-01T06:00:00+00:00",
  failed: true,
  command: "make update",
};

// Settings shows the update status known when it opened. The server's real reply is
// "off" for every fixture, so the states it can show are fulfilled here.
export async function runUpdateNotice({ page, base, expect, go, snap, overflow, record }) {
  const dialog = page.getByRole("dialog", { name: "Settings", exact: true }),
    notice = dialog.locator("[data-update-notice]");
  const open = async () => {
    await openPanel(page, "system");
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("heading", { name: "Installation & updates" })).toBeVisible();
  };
  const close = async () => {
    await dialog.getByRole("button", { name: "Back to Explorer", exact: true }).click();
    await expect(dialog).toHaveCount(0);
  };
  const pattern = base + "api/update";

  await go("explorer/");
  await open();
  await expect(dialog.getByRole("heading", { name: "Updates", exact: true })).toBeVisible();
  await expect(notice).toHaveCount(0);
  await close();
  record("update notice: off unless local.json turns it on");

  for (const [state, body, text] of [
    ["available", available, "AgentExpense 0.2.0 is available. You have 0.1.0."],
    ["current", current, "AgentExpense 0.1.0. No newer release as of"],
    ["failed", failed, "couldn’t read the list of releases"],
  ]) {
    const reply = async (route) => route.fulfill({ json: body });
    await page.route(pattern, reply);
    try {
      const read = page.waitForResponse((response) => response.url() === pattern);
      await go("explorer/");
      await read;
      await open();
      await expect(notice).toHaveAttribute("data-update-notice", state);
      await expect(notice).toContainText(text);
      if (state === "available") await expect(notice.locator("code")).toHaveText("make update");
      await notice.scrollIntoViewIfNeeded();
      await overflow("Settings update notice " + state);
      await snap("settings-update-" + state);
      await close();
    } finally {
      await page.unroute(pattern, reply);
    }
  }
  record("update notice: available, up to date and failed checks in Settings");
}
