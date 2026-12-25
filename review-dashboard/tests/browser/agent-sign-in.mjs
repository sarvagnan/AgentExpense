import assert from "node:assert/strict";
import { openPanel } from "./settings.mjs";

const agent = (id, display_name, state) => ({
  state,
  reason: null,
  adapter: { id, display_name, isolation: true, version: "1.0.0", tested: true },
  model: "fixture-model",
  effort: "medium",
  agent_pause: null,
});

// The sign-in runs in server/sign_in.py; its replies are fulfilled here, in order, because
// no test may sign in for real.
export async function runAgentSignIn({ page, base, expect, go, snap, overflow, record }) {
  const statusPath = base + "api/agent-status",
    path = base + "api/agent-sign-in";
  let run = null,
    status,
    sent = [];
  const answerStatus = (route) => route.fulfill({ json: status });
  const answer = async (route) => {
    const body = route.request().postDataJSON();
    if (body.action !== "status") sent.push(body);
    if (body.action === "start")
      run = {
        adapter: body.adapter,
        name: body.adapter === "codex" ? "Codex" : "Claude Code",
        state: "starting",
      };
    if (body.action === "code") run = { adapter: run.adapter, name: run.name, state: "confirming" };
    if (body.action === "cancel")
      run = { adapter: run.adapter, name: run.name, state: "cancelled" };
    return route.fulfill({ json: { run } });
  };
  const now = (values) => {
    run = { adapter: run.adapter, name: run.name, ...values };
  };
  await page.route(statusPath, answerStatus);
  await page.route(path, answer);
  try {
    // Codex, signed out, on Add: a link and a one-time code.
    status = {
      ...agent("codex", "Codex", "signed out"),
      reviewer: agent("claude", "Claude Code", "ready"),
    };
    await go("add/");
    const notice = page.locator(".agent-notice"),
      start = notice.getByRole("button", { name: "Sign in to Codex" });
    await expect(notice).toContainText("The agent isn’t signed in.");
    await start.click();
    await expect(notice).toContainText("Starting the Codex sign-in…");
    now({ state: "waiting", link: "https://auth.example.invalid/device", code: "AB12-C3D4E" });
    const link = notice.getByRole("link", { name: "Open the Codex sign-in page" });
    await expect(link).toHaveAttribute("href", "https://auth.example.invalid/device");
    await expect(link).toHaveAttribute("target", "_blank");
    await expect(link).toBeFocused();
    await expect(notice.locator("code")).toHaveText("AB12-C3D4E");
    await overflow("Codex sign-in");
    await snap("agent-sign-in-codex");
    // A reload finds the same sign-in.
    await go("add/");
    await expect(notice.locator("code")).toHaveText("AB12-C3D4E");
    await notice.getByRole("button", { name: "Cancel sign-in" }).click();
    await expect(start).toBeVisible();
    await start.click();
    now({ state: "failed", message: "The sign-in ran out of time. Start it again." });
    await expect(notice).toContainText("The sign-in didn’t work. The sign-in ran out of time.");
    await notice.getByRole("button", { name: "Try again" }).click();
    now({ state: "checking" });
    await expect(notice).toContainText("Signed in. Checking the agent…");
    status = { ...status, state: "ready" };
    now({ state: "done" });
    await expect(notice).toHaveCount(0, { timeout: 40_000 });
    assert.deepEqual(
      sent.map((body) => body.action),
      ["start", "cancel", "start", "start"],
    );
    record("agent sign-in: Codex link and code, reload, cancel, failure and success on Add");

    // Settings: replace a working sign-in, and sign a Claude Code reviewer in with a pasted code.
    sent = [];
    run = null;
    status = { ...status, reviewer: agent("claude", "Claude Code", "signed out") };
    await go("explorer/");
    await openPanel(page, "agents");
    const cards = page.locator(".model-card"),
      adding = cards.nth(0),
      review = cards.nth(1);
    await adding.getByRole("button", { name: "Sign in to Codex again" }).click();
    await expect(adding).toContainText("Codex is signed out as soon as this starts.");
    await adding.getByRole("button", { name: "Keep the current one" }).click();
    assert.deepEqual(sent, []);
    await review.getByRole("button", { name: "Sign in to Claude Code" }).click();
    now({ state: "waiting", link: "https://claude.example.invalid/authorize", paste: true });
    const code = review.getByLabel("Paste the code it gives you"),
      finish = review.getByRole("button", { name: "Finish sign-in" });
    await expect(finish).toBeDisabled();
    await code.fill("fictional-code#state");
    await overflow("Claude Code sign-in");
    await snap("agent-sign-in-claude");
    // Settings' own form sees no change, so it has nothing to save.
    await expect(page.locator(".settings-form .dialog-footer button.primary:enabled")).toHaveCount(
      0,
    );
    await code.press("Enter");
    await expect(review).toContainText("Checking the code…");
    now({ state: "failed", message: "That code wasn’t accepted." });
    await expect(review).toContainText("The sign-in didn’t work. That code wasn’t accepted.");
    assert.deepEqual(sent, [
      { action: "start", adapter: "claude" },
      { action: "code", adapter: "claude", code: "fictional-code#state" },
    ]);
    record("agent sign-in: again for Codex, pasted code for the reviewer in Settings");
  } finally {
    await page.unroute(statusPath, answerStatus);
    await page.unroute(path, answer);
  }
  await go("explorer/");
}
