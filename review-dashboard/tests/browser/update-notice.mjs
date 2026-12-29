import { openPanel } from "./settings.mjs";
import { expectInjectedHttp } from "./expected-errors.mjs";
const available = {
  enabled: true,
  current: "0.1.0",
  latest: "0.2.0",
  checkedAt: "2026-11-01T06:00:00+00:00",
  failed: false,
  command: "make update",
};
const current = { ...available, latest: null };
const failed = { ...current, failed: true };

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
    ["current", current, "You are on the latest version (0.1.0), as of"],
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

  // An installation that manages itself: the replies of server/maintenance.py, in order.
  // The server goes away while it updates, and comes back as the new version.
  const base_ = { enabled: false, current: "0.1.0", manage: true };
  const offer = {
    action: "check",
    state: "available",
    to: "0.2.0",
    notes: "## [0.2.0] - 2026-11-05\n\n### Added\n\n- A **new** button,\n  on two lines.",
  };
  const install = { action: "install", state: "running", to: "0.2.0", step: "Installing" };
  let reply = { ...base_, run: null },
    away = false,
    sent = [];
  const answer = async (route) => {
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON();
      sent.push(body);
      const run =
        body.action === "check"
          ? { action: "check", state: "running" }
          : body.action === "install"
            ? install
            : { action: "restart", state: "running" };
      reply = { ...reply, run };
      return route.fulfill({ status: 202, json: reply });
    }
    if (!away) return route.fulfill({ json: reply });
    // What a proxy such as Tailscale Serve answers while the server is stopped.
    expectInjectedHttp(page, pattern, 502);
    return route.fulfill({ status: 502, body: "" });
  };
  await page.route(pattern, answer);
  try {
    const read = page.waitForResponse((response) => response.url() === pattern);
    await go("explorer/");
    await read;
    await open();
    const check = notice.getByRole("button", { name: "Check for updates" }),
      update = notice.getByRole("button", { name: "Update to 0.2.0" }),
      status = notice.getByRole("status");
    await expect(status).toHaveText(
      "You have AgentExpense 0.1.0. Check whether it is the latest version.",
    );
    await check.click();
    await expect(status).toHaveText("Checking for updates…");
    await expect(check).toBeDisabled();
    reply = { ...base_, latest: "0.2.0", run: offer };
    await expect(status).toHaveText("AgentExpense 0.2.0 is available. You have 0.1.0.");
    await notice.getByText("What’s new in 0.2.0").click();
    await expect(notice.getByText("A new button, on two lines.")).toBeVisible();
    await overflow("Settings update offer");
    await snap("settings-update-offer");
    await update.click();
    await expect(status).toContainText("Updating to 0.2.0. Installing…");
    away = true;
    await expect(status).toContainText("The server is stopped for now…");
    await overflow("Settings update running");
    await snap("settings-update-running");
    away = false;
    reply = { ...base_, current: "0.2.0", run: { ...install, state: "done" } };
    await expect(status).toHaveText("Updated to 0.2.0. You are on the latest version (0.2.0).");
    await expect(notice.getByRole("button", { name: "Reload the page" })).toBeVisible();
    await snap("settings-update-done");
    await check.click();
    await expect(status).toHaveText("Checking for updates…");
    reply = {
      ...base_,
      run: { ...install, state: "failed", message: "Installing failed.", restored: true },
    };
    await expect(status).toContainText("The update to 0.2.0 didn’t go through.");
    await expect(status).toContainText("Installing failed.");
    await notice.getByRole("button", { name: "Restart server" }).click();
    await notice.getByRole("button", { name: "Cancel" }).click();
    await notice.getByRole("button", { name: "Restart server" }).click();
    await snap("settings-update-restart");
    await notice.getByRole("button", { name: "Restart", exact: true }).click();
    await expect(status).toHaveText("Restarting the server…");
    reply = { ...base_, run: { action: "restart", state: "done" } };
    await expect(status).toHaveText("The server restarted.");
    expect(sent).toEqual([
      { action: "check" },
      { action: "install", to: "0.2.0" },
      { action: "check" },
      { action: "restart" },
    ]);
    await close();
    // Opened again, the section shows where the installation stands, not old news.
    await open();
    await expect(status).toHaveText(
      "You have AgentExpense 0.1.0. Check whether it is the latest version.",
    );
    await close();
  } finally {
    await page.unroute(pattern, answer);
  }
  record("update notice: check, update through a server restart, failure and restart");
}
