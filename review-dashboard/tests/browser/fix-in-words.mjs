import { chooseAccount } from "./account-picker.mjs";
import assert from "node:assert/strict";
import { openPanel } from "./settings.mjs";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { guard } from "./held.mjs";

export async function refuseWordsAfterEscape({ page, base, expect, dialog }) {
  const path = base + "api/changes/words";
  let received = false,
    release,
    work;
  const held = new Promise((resolve) => (release = resolve));
  const refuse = async (route) => {
    received = true;
    work = guard(route, async () => {
      await held;
      await route.fulfill({ status: 409, json: { detail: "Fictional words refusal" } });
    });
    await work;
  };
  await page.route(path, refuse, { times: 1 });
  try {
    expectInjectedHttp(page, path, 409);
    await dialog.getByRole("button", { name: "Ask the agent" }).click();
    await expect.poll(() => received).toBe(true);
    for (let i = 0; i < 3; i++) {
      await page.keyboard.press("Escape");
      await expect(dialog).toBeVisible();
    }
    release();
    const error = await work;
    if (error) throw error;
    await expect(dialog.getByRole("alert")).toContainText("Fictional words refusal");
    await expect(dialog.getByRole("button", { name: "Ask the agent" })).toBeEnabled();
  } finally {
    release();
    await page.unroute(path, refuse);
  }
}

const NOVEL = "000000000000c004",
  RULE = "f00000000000c001",
  LIBRARY = "Expenses:Learning:Willow Library";
const change = (records, fields) => ({
  records,
  ...Object.fromEntries(
    ["date", "description", "category", "postings", "schedule", "add-note", "remove-note"].map(
      (key) => [key, fields[key] ?? null],
    ),
  ),
});
const answer = (status, message, changes = []) => ({ answer: { status, message, changes } });

/** A correction in the owner's words: asked from an entry, a rule and Queue, then approved. */
export async function runFixInWords({
  page,
  base,
  expect,
  control,
  go,
  overflow,
  snap,
  record,
  quiesce,
}) {
  await quiesce();
  await control("reset-review", {});
  await control("change-sets", {});
  const before = await control("agent-steps", {
    steps: [
      answer("question", "Which category should it have?"),
      answer("changes", "The novel moves to Willow Library, and its rule follows.", [
        change([NOVEL, RULE], { category: LIBRARY }),
      ]),
    ],
  });
  const dialog = page.getByRole("dialog", { name: "Fix in words" }),
    detail = page.locator(".draft-detail"),
    // The agent's progress line has a status of its own while it works.
    state = detail.locator("[aria-label='Next step'] > [role=status]"),
    messages = detail.getByRole("list", { name: "Messages" });
  try {
    await go("explorer/?month=2026-10&q=willow");
    await page.locator(".entries-panel").getByText("Willow novel", { exact: true }).click();
    const entry = page.locator("#transaction-inspector");
    const opener = entry.getByRole("button", { name: "Fix in words" });
    await opener.click();
    const field = dialog.getByLabel("What should change?");
    await expect(field).toBeFocused();
    await expect(dialog).toContainText("Willow novel");
    await expect(dialog.getByRole("button", { name: "Ask the agent" })).toBeDisabled();
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(opener).toBeFocused();
    await opener.click();
    await field.fill("Wrong category.\nThe rule too.");
    await overflow("Fix in words dialog");
    await snap("words-dialog");
    await refuseWordsAfterEscape({ page, base, expect, dialog });
    record("fix-in-words: repeated Escape keeps a failed request visible");
    await dialog.getByRole("button", { name: "Ask the agent" }).click();

    await expect(state).toContainText("The agent has a question", {
      timeout: 60000,
    });
    await expect(messages).toContainText("The rule too.");
    await expect(detail.getByRole("button", { name: /^Save/ })).toHaveCount(0);
    await overflow("Fix in words question");
    await snap("words-question");
    await detail.getByLabel("Your answer").fill("Library");
    await detail.getByRole("button", { name: "Send to the agent" }).click();
    const save = detail.getByRole("button", { name: "Save 2 changes" });
    await expect(save).toBeEnabled({ timeout: 60000 });
    await expect(detail).toContainText("Willow Library");
    await expect(detail).toContainText("Recurring rule, future payments");
    await expect(page.locator(".draft-queue")).toContainText("To check");
    await overflow("Fix in words preview");
    await snap("words-preview");
    // Unsent words would be lost by a save, so it waits for them.
    const more = detail.getByLabel("Ask for something different");
    await more.fill("Also");
    await expect(save).toBeDisabled();
    await more.fill("");
    await save.click();
    await expect(page.getByText("Saved 2 changes.")).toBeVisible({ timeout: 60000 });
    await expect(detail.getByRole("list", { name: "Messages" })).toHaveCount(0);
    const queue = await (await page.request.get(base + "api/drafts?include_added=true")).json();
    assert.ok(!queue.some?.((draft) => draft.words));
    record("fix-in-words: question, preview and one save");

    await control("agent-steps", { steps: [{ kind: "held" }, answer("question", "Which one?")] });
    await page.getByRole("button", { name: "Fix in words" }).click();
    await field.fill("Move the novel");
    await dialog.getByRole("button", { name: "Ask the agent" }).click();
    await detail.getByRole("button", { name: "Stop", exact: true }).click();
    await expect(state).toContainText("You stopped the agent");
    await expect(messages).toContainText("Move the novel");
    await expect(page.locator(".draft-queue")).toContainText("Stopped");
    await snap("words-stopped");
    await detail.getByRole("button", { name: "Try again" }).click();
    await expect(state).toContainText("The agent has a question", { timeout: 60000 });
    await detail.getByRole("button", { name: "Discard", exact: true }).click();
    await expect(page.getByText("Item moved to Trash.").first()).toBeVisible();
    record("fix-in-words: Stop keeps the words, and Try again asks the agent once more");

    await control("agent-steps", {
      steps: [answer("cannot", "Add new accounts in Settings, under Accounts & categories.")],
    });
    await page.getByRole("button", { name: "Fix in words" }).click();
    await field.fill("Open an account");
    await dialog.getByRole("button", { name: "Ask the agent" }).click();
    await expect(state).toContainText("can’t do this", { timeout: 60000 });
    await snap("words-cannot");
    await detail.getByRole("button", { name: "Discard", exact: true }).click();
    await expect(page.getByText("Item moved to Trash.").first()).toBeVisible();
    record("fix-in-words: a request the agent can’t do, and Discard");
  } finally {
    await control("agent-steps", before);
    await quiesce();
    await control("reset-review", {});
  }
}

/** Settings that replaced terminal steps: openings, the whole rules file and full checks. */
export async function runOwnerTools({ page, base, persona, expect, go, overflow, snap, record }) {
  const settings = page.getByRole("dialog", { name: "Settings", exact: true }),
    task = (name) => settings.locator(".settings-tasks").getByRole("button", { name }),
    editor = settings.locator(".owner-settings");
  await go("explorer/");
  await openPanel(page, "instructions");
  await task("Whole rules file").click();
  const file = editor.getByLabel("AGENTS.md"),
    original = await file.inputValue();
  await file.fill(original.trimEnd() + "\n\n## House notes\n\nKeep it short.\n");
  await editor.getByRole("button", { name: "Preview" }).click();
  const added = editor.locator('.line-changes [data-kind="added"]');
  await expect(added.filter({ hasText: "Keep it short." })).toHaveCount(1);
  await expect(editor.locator('.line-changes [data-kind="removed"]')).toHaveCount(0);
  await overflow("Whole rules file");
  await snap("settings-rules-file");
  await editor.getByRole("button", { name: "Confirm changes" }).click();
  await expect(editor.getByText(/^Saved\./)).toBeVisible();
  await expect(file).toHaveValue(/Keep it short\./);
  await file.fill(original);
  await editor.getByRole("button", { name: "Preview" }).click();
  await editor.getByRole("button", { name: "Confirm changes" }).click();
  await expect(editor.getByText(/^Saved\./)).toBeVisible();
  record("settings: the whole rules file shows its changed lines and saves");

  const pattern = base + "api/full-check",
    problem = { check: "Git", status: "warn", detail: "git is missing", fix: "Install git." };
  let status = { running: false, result: null };
  const reply = async (route) => {
    if (route.request().method() === "POST") status = { running: true, result: null };
    await route.fulfill({ json: status });
  };
  await page.route(pattern, reply);
  try {
    await settings.getByRole("button", { name: /^Back to/ }).click();
    await openPanel(page, "system");
    const checks = settings.locator(".full-check"),
      run = checks.getByRole("button", { name: "Run full checks" });
    await run.click();
    await expect(checks.getByRole("status")).toContainText("Checking…");
    await expect(run).toBeDisabled();
    status = {
      running: false,
      result: {
        finished_at: "2026-10-31T12:00:00+00:00",
        ledger: { ok: true, message: "Generated 40 entries and 3 forecast rules" },
        computer: { ok: true, message: "", rows: [problem] },
      },
    };
    await expect(checks.getByRole("status")).toContainText("The ledger passed.");
    await expect(checks).toContainText("setup works. It could be improved:");
    await expect(checks).toContainText("git is missing");
    await expect(checks.getByText("Generated 40 entries")).toBeHidden();
    await checks.getByText("Show details").click();
    await expect(checks.getByText("Generated 40 entries")).toBeVisible();
    await run.scrollIntoViewIfNeeded();
    await overflow("Full checks");
    await snap("settings-full-checks");
    record("settings: full checks run and show what to fix");
  } finally {
    await page.unroute(pattern, reply);
  }

  await settings.getByRole("button", { name: /^Back to/ }).click();
  await openPanel(page, "account");
  await task("Starting balances").click();
  const account = editor.getByRole("combobox", { name: "Account", exact: true }),
    amount = editor.getByLabel(/^Opening balance in/);
  await expect(account).toBeVisible();
  const detail = await (
    await page.request.post(base + "api/settings/owner", { data: { action: "view" } })
  ).json();
  const name = Object.keys(detail.openings)[0];
  if (!name) {
    assert.equal(persona, "empty", "Only the empty ledger has no starting balance to correct");
    return;
  }
  await chooseAccount(account, name);
  const saved = await amount.inputValue();
  await amount.fill(saved + "x");
  await editor.getByRole("button", { name: "Preview" }).click();
  await expect(editor.getByRole("alert")).toContainText("Enter a number");
  const previous = await editor.locator('input[name="previous"]').inputValue();
  await amount.fill("1234");
  await editor.getByRole("button", { name: "Preview" }).click();
  await expect(editor.getByText(`Opening balance · ${previous} → 1234`)).toBeVisible();
  await overflow("Starting balances");
  await snap("settings-openings");
  await editor.getByRole("button", { name: "Edit", exact: true }).click();
  await expect(amount).toHaveValue("1234");
  record("settings: a starting balance is offered with its correction");
}
