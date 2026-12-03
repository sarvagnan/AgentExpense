import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { loadavg } from "node:os";
import { join } from "node:path";
import { actionTimer } from "./action-timing.mjs";

const pending = ["[data-action-state]", ".live-notice"];

export async function runResponsiveness({
  page,
  stage,
  engine,
  theme,
  width,
  expect,
  control,
  quiesce,
  record,
}) {
  expect = expect.configure({ timeout: 20000 });
  const { base, persona, format3 } = stage;
  const { measure, summary } = await actionTimer(page, {
    persona,
    engine,
    theme,
    width,
    format: format3 ? 3 : 2,
    fixture: process.env.BROWSER_LARGE === "1" ? "large" : persona,
  });
  const failures = [];
  async function group(label, run) {
    try {
      await run();
      record("Responsiveness: " + label);
    } catch (error) {
      failures.push(new Error(label, { cause: error }));
      console.log("RESPONSIVENESS_FAILURE " + label + "\n" + error.stack);
    }
  }
  const button = (name) => page.getByRole("button", { name, exact: true });
  const heading = (name) => page.getByRole("heading", { name, exact: true }).first();
  const dialog = (name) => page.getByRole("dialog", { name, exact: true });
  const words = page.locator("#expense-words");
  const usual = page.getByRole("complementary", { name: "Usual payment" });
  const result = page.locator(".just-added-row");
  const click = (name, target, complete, watch = pending) =>
    measure(name, { target, watch }, () => target.click(), complete);
  const input = (name, target, action, complete, watch) =>
    measure(name, { target, event: "input", watch }, action, complete);
  const open = (path) => page.goto(base + path, { waitUntil: "domcontentloaded" });
  const ready = async (target) => {
    await expect(target).toBeVisible();
    await expect(page.locator(".loading-state")).toHaveCount(0);
  };
  async function read(path) {
    const response = await fetch(base + "api/" + path);
    assert.ok(response.ok, path + " returned " + response.status);
    return response.json();
  }
  async function fixtureFile(path, name, mimeType) {
    const response = await fetch(base + "__test/" + path, { method: "POST" });
    assert.ok(response.ok, path + " returned " + response.status);
    return { name, mimeType, buffer: Buffer.from(await response.arrayBuffer()) };
  }
  function navigate(path, label, target) {
    return measure(
      label,
      { navigation: true },
      () => open(path),
      () => ready(target),
    );
  }
  console.log("RESPONSIVENESS_LOAD " + JSON.stringify({ width, phase: "start", load: loadavg() }));
  try {
    await control("gate", { state: "ready" });
    for (const [path, label, target] of [
      ["add", "Add", words],
      ["queue", "Queue", heading("Queue")],
      ["review", "Review", page.locator(".server-review-content")],
      ["explorer", "Explorer", heading("Explorer")],
      ["atlas", "Atlas", heading("Atlas")],
      ["journal", "Journal", heading("Journal")],
      ["forecast", "Forecast", heading(/^Forecast(?: · [A-Z]{3})?$/)],
      ["account-summary", "Accounts", heading("Accounts")],
      ["statements", "Statements", page.locator(".content h1").first()],
      ["trash", "Trash", heading("Trash")],
    ]) {
      await group(label + " navigation", () => navigate(path + "/", "Open " + label, target));
    }
    await group("In-app navigation", async () => {
      await open("add/");
      const nav = page.locator(width > 760 ? ".sidebar nav" : ".phone-live-nav");
      await click(
        "Navigate to Queue",
        nav.locator('a[href$="queue/"]'),
        () => ready(heading("Queue")),
        [".content h1"],
      );
      await click(
        "Navigate to Review",
        nav.locator('a[href$="review/"]'),
        () => ready(page.locator(".server-review-content")),
        [".content h1", ".server-review"],
      );
    });
    await group("Settings", async () => {
      await open("add/");
      const settings = dialog("Settings");
      const field = settings.getByLabel("Name", { exact: true });
      await click(
        "Open Settings",
        page.locator(".identity:visible"),
        () => expect(field).toBeEditable(),
        ["#settings-title"],
      );
      const name = "Fictional timing ledger " + width;
      await field.fill(name);
      await click(
        "Save ledger name",
        button("Save changes"),
        () => expect(settings).toHaveCount(0),
        ["#settings-title", ...pending],
      );
      await click(
        "Reopen Settings",
        page.locator(".identity:visible"),
        () => expect(settings).toBeVisible(),
        ["#settings-title"],
      );
      const limit = settings.getByLabel("Keep in Trash", { exact: true });
      await expect(limit).toBeEnabled();
      await input(
        "Preview Trash time limit",
        limit,
        () => limit.selectOption("3"),
        () => expect(settings.locator(".limit-effect")).toContainText(/Trash/i),
        [".limit-effect"],
      );
      await click(
        "Save Trash time limit",
        button("Save changes"),
        () => expect(settings).toHaveCount(0),
        ["#settings-title", ...pending],
      );
      assert.equal((await read("settings/retention")).trash_days, 3);
      assert.equal((await read("settings")).name, name);
    });
    await group("Accounts", async () => {
      const { accounts } = JSON.parse(
        await readFile(join(stage.ledger, "data/accounts.json"), "utf8"),
      );
      const fixed = Object.keys(accounts).find((id) => accounts[id].kind === "bank");
      await open("account-summary/?account=" + encodeURIComponent(fixed));
      await click(
        "Read account details",
        button("Account details"),
        () => expect(page.locator(".account-details-facts").last()).toBeVisible(),
        ["#account-details-title", ".account-details-facts"],
      );
      const close = dialog("Account details").getByRole("button", {
        name: "Close Account details",
        exact: true,
      });
      await measure(
        "Close account details by keyboard",
        { target: close, event: "keydown", watch: ["#account-details-title"] },
        () => close.press("Escape"),
        () => expect(dialog("Account details")).toHaveCount(0),
      );
    });
    await group("Read Rules", async () => {
      await open("forecast/");
      await click("Read Rules", button("Rules"), () => expect(button("New rule")).toBeEnabled(), [
        ".rules-page h1",
        ".rules-list",
      ]);
    });
    await group("Forecast overview", async () => {
      await click(
        "Open Forecast overview",
        button("Overview"),
        () => expect(page.locator(".forecast-chart-panel").first()).toBeVisible(),
        [".forecast-chart-panel h2"],
      );
    });
    if (!format3) {
      let recurring;
      await group("Seed Rules", async () => {
        await quiesce();
        recurring = await control("rules", {});
      });
      await group("Add as usual", async () => {
        await open("add/");
        await ready(words);
        const text = "Birch rent 100 " + recurring.currency;
        await input(
          "Type usual payment and see hint",
          words,
          () => words.fill(text),
          () => expect(usual).toContainText("Birch rent"),
          [".rule-guess"],
        );
        const date = usual.getByLabel("Payment date");
        await date.fill("2026-11-12");
        await usual.getByLabel("This payment only", { exact: true }).check();
        await click(
          "Add as usual",
          button("Add as usual"),
          () => expect(result.filter({ hasText: "Birch rent" })).toContainText("Added"),
          [".add-savebar", ".just-added-row", ...pending],
        );
      });
      await group("Receipt upload and agent intake", async () => {
        await quiesce();
        await open("add/");
        const file = await fixtureFile("receipt", "Fictional-receipt.png", "image/png");
        const upload = page.getByLabel("Upload files", { exact: true });
        await expect(upload).toBeEnabled();
        await input(
          "Upload receipt",
          upload,
          () => upload.setInputFiles(file),
          () => expect(page.locator(".file-interpretation")).toContainText(file.name),
          [".pending-upload", ".file-interpretation"],
        );
        await button("Remove " + file.name).click();
        await expect(page.locator(".file-interpretation")).toHaveCount(0);
        await words.fill("Pine studio subscription 22 " + recurring.currency);
        await click(
          "Continue to fake agent",
          button("Continue"),
          () => expect(result.filter({ hasText: "Pine studio" })).toContainText("Added"),
          [".add-savebar", ".just-added-row", ...pending],
        );
      });
      await group("Save rule", async () => {
        await quiesce();
        await open("forecast/?section=rules");
        const row = page.getByRole("article", { name: "Birch rent", exact: true });
        const editor = dialog("Edit rule");
        await click(
          "Open rule editor",
          row.getByRole("button", { name: "Edit rule" }),
          () => expect(editor.getByLabel("Description", { exact: true })).toBeEditable(),
          ["[role=dialog] h2"],
        );
        const schedule = editor.getByLabel("Schedule", { exact: true });
        await input(
          "Select rule schedule",
          schedule,
          () => schedule.selectOption("year"),
          () => expect(schedule).toHaveValue("year"),
        );
        await click("Save rule", button("Save rule"), () => expect(editor).toHaveCount(0), [
          "[role=dialog] h2",
          ...pending,
        ]);
      });
      await group("Queue and Trash", async () => {
        await quiesce();
        const seed = await control("retention-queue", { aged: true });
        await open("queue/");
        const detail = page.getByRole("article", { name: "Item details" });
        await click(
          "Open saved Queue item",
          page.locator(".draft-row").filter({ hasText: "Fictional saved words" }),
          () =>
            expect(detail.getByRole("textbox", { name: "Your words", exact: true })).toBeVisible(),
          [".draft-detail h2", ".draft-words"],
        );
        const field = detail.getByRole("textbox", { name: "Your words", exact: true });
        const text = "Fictional updated words";
        await input(
          "Autosave Queue words",
          field,
          () => field.fill(text),
          () => expect.poll(async () => (await read("drafts/" + seed.editing)).text).toBe(text),
        );
        await click(
          "Discard Queue item",
          detail.getByRole("button", { name: "Discard", exact: true }),
          () =>
            expect(page.locator(".drafts-page > .live-notice")).toContainText(
              "Item moved to Trash.",
            ),
          [".draft-detail h2", ...pending],
        );
        await open("trash/?item=" + seed.editing);
        const item = page.locator(".trash-row").filter({ hasText: text });
        await click(
          "Restore Queue item",
          item.getByRole("button", { name: "Restore", exact: true }),
          () => expect(item).toHaveCount(0),
          [".trash-row", ...pending],
        );
      });
      await group("Review", async () => {
        await quiesce();
        await control("review-action-scenario", {});
        await open("review/");
        const row = page.locator(".review-rest-row").filter({ hasText: "Willow review decision" });
        const more = page.getByRole("button", { name: /Show .* more/ });
        await expect(page.locator(".server-review-content")).toBeVisible();
        while (!(await row.count()) && (await more.count())) await more.first().click();
        await click(
          "Open Review decision",
          row.getByRole("button", { name: "Review", exact: true }),
          () => expect(page.getByRole("dialog")).toBeVisible(),
          ["[role=dialog] h2"],
        );
        await page.getByLabel("Ledger account", { exact: true }).fill("Expenses:Review Coverage");
        await click(
          "Resolve Review item",
          page.getByRole("dialog").getByRole("button", { name: /^(Resolve|Confirm)$/ }),
          () => expect(row).toHaveCount(0),
          ["[role=dialog] h2", ...pending],
        );
      });
      await group("Edit", async () => {
        await quiesce();
        const seed = await control("retention", {});
        await open("explorer/?month=2026-11&entry=" + seed.plain);
        const editor = page.getByRole("article", { name: "Edit entry", exact: true });
        const desc = editor.getByLabel("Description", { exact: true });
        await click(
          "Open entry editor",
          page.locator("#transaction-inspector").getByRole("button", { name: "Edit", exact: true }),
          () => expect(desc).toBeEditable(),
          [".hand-finish h2", ...pending],
        );
        await desc.fill("Willow lunch corrected");
        await click(
          "Save correction",
          editor.getByRole("button", { name: "Save", exact: true }),
          () => expect(page.getByText("Correction saved", { exact: true })).toBeVisible(),
          [".hand-finish", ...pending],
        );
        await open("explorer/?month=2026-11&entry=" + seed.plain);
        const inspector = page.locator("#transaction-inspector");
        await click(
          "Open Delete confirmation",
          inspector.getByRole("button", { name: "Delete", exact: true }),
          () => expect(dialog("Move this entry to Trash?")).toBeVisible(),
          ["[role=dialog] h2"],
        );
        await click(
          "Move entry to Trash",
          button("Move to Trash"),
          () =>
            expect(page.locator(".retention-notice")).toContainText(
              "Willow lunch corrected moved to Trash",
            ),
          ["[role=dialog] h2", ".retention-notice", ...pending],
        );
        await open("trash/");
        const item = page.locator(".trash-row").filter({ hasText: "Willow lunch corrected" });
        await click(
          "Restore entry",
          item.getByRole("button", { name: "Restore", exact: true }),
          () => expect(item).toHaveCount(0),
          [".trash-row", ...pending],
        );
      });
      await group("Statements", async () => {
        await quiesce();
        const config = await control("scenario", { mode: "ready" });
        const file = await fixtureFile(
          "statement?identifier=9001&currency=" + config.currency + "&foreign=" + config.foreign,
          "Fictional-statement.pdf",
          "application/pdf",
        );
        await open("add/");
        const upload = page.getByLabel("Upload files", { exact: true });
        await expect(upload).toBeEnabled();
        await input(
          "Upload statement",
          upload,
          () => upload.setInputFiles(file),
          () => expect(page.locator(".file-interpretation")).toContainText("Statement"),
          [".pending-upload", ".file-interpretation"],
        );
        await click(
          "Read statement",
          button("Continue"),
          () => expect(result.filter({ hasText: file.name })).toContainText("Needs decisions"),
          [".add-savebar", ".just-added-row", ...pending],
        );
        const session = (await read("statements")).sessions.find(
          (row) => row.original_name === file.name,
        );
        await open("queue/?session=" + session.id);
        await click(
          "Open statement checklist",
          button("Review checklist"),
          () => expect(button("Review apply")).toBeVisible(),
          [".statement-current h3", ".statement-checklist", ...pending],
        );
        for (const decision of await page
          .locator('.statement-checklist select[id^="decision-"]:enabled')
          .all())
          await decision.selectOption("pending");
        await button("Review apply").click();
        await click(
          "Apply statement",
          button("Apply statement"),
          () => expect(heading("Statement applied")).toBeVisible({ timeout: 180000 }),
          ["[role=dialog] h2", ".statement-current h3", ...pending],
        );
      });
      await group("Bill", async () => {
        await quiesce();
        const seed = await control("varying", { preserve: true });
        await open("add/");
        await words.fill("Hearth Energy 125.25 " + seed.currency);
        await usual.getByLabel("Bill only. Not paid yet", { exact: true }).check();
        await usual.getByLabel("Received", { exact: true }).fill("2026-11-02");
        await click(
          "Save bill",
          button("Save bill"),
          () => expect(result.first()).toContainText("Bill saved"),
          [".add-savebar", ".just-added-row", ...pending],
        );
      });
    }
  } finally {
    summary();
    console.log("RESPONSIVENESS_LOAD " + JSON.stringify({ width, phase: "end", load: loadavg() }));
  }
  assert.equal(failures.length, 0, failures.map((error) => error.message).join(", "));
}
