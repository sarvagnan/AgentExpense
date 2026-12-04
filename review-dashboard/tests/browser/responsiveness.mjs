import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { loadavg } from "node:os";
import { join } from "node:path";
import { actionTimer } from "./action-timing.mjs";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { hold } from "./held.mjs";
import { holdWrite } from "./immediate-actions.mjs";

const pending = ["[data-action-state]", ".live-notice"];
const saves = {
  "Save ledger name": ["settings/name"],
  "Save Trash time limit": ["retention/operations/*"],
  "Save rule": ["rules/operations/*", "POST", []],
  "Save correction": ["drafts/*/hand-form"],
  "Move entry to Trash": ["retention/operations/*"],
  "Restore entry": ["retention/operations/*"],
  "Discard Queue item": ["drafts/*", "DELETE"],
  "Restore Queue item": ["retention/operations/*"],
  "Resolve Review item": ["review/actions", "POST", ["data-status", "review/details", "health"]],
  "Separate duplicate": ["review/actions", "POST", ["data-status", "review/details"]],
  "Keep selected as is": ["review/actions", "POST", ["data-status", "review/details"]],
  "Apply statement": ["statements/*/apply"],
  "Save bill": ["drafts/*", "PATCH", ["data-status", "drafts?*"]],
  "Add as usual": ["drafts/*", "PATCH"],
  "Upload statement": ["drafts/*/files", "POST", [], "Fictional-statement.pdf"],
  "Upload receipt": ["drafts/*/files", "POST", [], "Fictional-receipt.png"],
};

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
  const holdSaves = process.env.BROWSER_SAVE_ACK === "1";
  const statementOnly = process.env.BROWSER_STATEMENT_TIMING === "1";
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
    if (statementOnly && label !== "Statements") return;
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
  async function check(name, kind, verify) {
    try {
      await verify();
      console.log("SAVE_ACK_CHECK", name, kind, "pass");
      return true;
    } catch (error) {
      failures.push(new Error(`${name} ${kind}`, { cause: error }));
      console.log("SAVE_ACK_CHECK", name, kind, "fail", error.message);
      return false;
    }
  }
  function receipt(name, submission) {
    return page.waitForResponse(
      async (response) => {
        const submitted =
          response.url() === submission.url() &&
          response.request().method() === submission.method();
        if (!response.ok()) return submitted;
        const path = new URL(response.url()).pathname;
        if (name === "Save correction") return /\/entries\/[^/]+\/corrections\/[^/]+$/.test(path);
        if (name === "Apply statement" || name === "Save bill" || name === "Add as usual") {
          if (response.request().method() !== "GET") return false;
          const statement = name === "Apply statement";
          if (!(statement ? /\/statements\/[^/]+$/ : /\/drafts\/[^/]+$/).test(path)) return false;
          const value = await response.json().catch(() => null);
          return statement
            ? value?.state === "applied"
            : value?.state === "added" &&
                (name === "Save bill"
                  ? value.result?.outcome === "bill"
                  : value.result?.usual_payment);
        }
        return submitted;
      },
      { timeout: 90000 },
    );
  }
  async function exercise(name, options, action, complete) {
    if (!holdSaves || !saves[name]) return measure(name, options, action, complete);
    const [path, method = "POST", views = ["data-status"], file] = saves[name];
    if (views.length) {
      await expect(options.target).toBeVisible();
      await expect(options.target).toBeEnabled();
    }
    const write = await holdWrite(page, base + "api/" + path, { method });
    const reloads = await Promise.all(
      views.map((view) =>
        hold(page, base + "api/" + view, {
          repeat: true,
          limit: 45000,
          transform: name === "Keep selected as is" && view === "review/details" ? () => "{" : null,
        }),
      ),
    );
    if (name === "Save bill") {
      let receiptRead = false;
      reloads.push(
        await hold(page, base + "api/drafts/*", {
          repeat: true,
          limit: 45000,
          accept(body, response) {
            if (response.status() !== 200) return false;
            const draft = JSON.parse(body);
            if (draft.state !== "added" || draft.result?.outcome !== "bill") return false;
            const wait = receiptRead;
            receiptRead = true;
            return wait;
          },
        }),
      );
    }
    let finished;
    try {
      await action();
      const submission = await write.ready;
      const submittedPath = new URL(submission.url()).pathname.split("/api/").at(-1);
      let acceptSlot = page
        .locator(`.action-feedback [data-action-path=${JSON.stringify(submittedPath)}]:visible`)
        .first()
        .getByRole("status");
      if (file)
        acceptSlot = page.locator(".pending-upload").filter({ hasText: file }).locator("small");
      else if (name === "Save correction")
        acceptSlot = page
          .getByRole("article", { name: "Edit entry", exact: true })
          .locator(".action-feedback [role=status]");
      else if (name === "Add as usual" || name === "Save bill")
        acceptSlot = page.locator(".add-page .add-savebar strong");
      await check(name, "accepted", () =>
        expect(acceptSlot).toContainText(/\bAccepted\b/i, { timeout: 5000 }),
      );
      const committed = reloads.length ? receipt(name, submission) : null;
      committed?.catch(() => {});
      await write.release();
      if (!committed) return await complete();
      const response = await committed;
      if (!response.ok())
        throw Error(`${name}: HTTP ${response.status()} ${await response.text()}`);
      if (name === "Resolve Review item") {
        await check(name, "stale", () =>
          expect(page.locator(".data-refresh-notice")).toContainText("previous saved version", {
            timeout: 4000,
          }),
        );
        const health = reloads[views.indexOf("health")];
        await health.ready;
        await health.release();
      }
      finished = await check(name, "saved", async () => {
        await complete();
        if (name === "Save ledger name" || name === "Save Trash time limit")
          await expect(page.locator(".data-refresh-notice")).toContainText("Settings saved.");
        if (name === "Resolve Review item") {
          await expect(page.getByRole("dialog")).toHaveCount(0);
          await expect(page.locator(".review-notice")).toContainText("Review saved to the ledger.");
        }
        if (name === "Apply statement")
          await expect(dialog("Apply this statement?")).toHaveCount(0);
        await Promise.all(reloads.map((reload) => reload.ready));
      });
      if (finished && name === "Keep selected as is") {
        await reloads[views.indexOf("review/details")].release();
        await check(name, "details failed", async () => {
          await expect(page.locator(".server-review-content .message.error")).toBeVisible();
          await complete();
        });
      }
      if (name === "Move entry to Trash")
        await check(name, "prefix", async () => {
          const notice = page.locator(".data-refresh-notice");
          await expect(notice).toContainText("previous saved version");
          await expect(notice).not.toContainText("Settings saved.");
        });
    } finally {
      await write.release();
      await Promise.all(reloads.map((reload) => reload.release()));
    }
    if (!finished) await complete();
  }
  const click = (name, target, complete, watch = pending) =>
    exercise(name, { target, watch }, () => target.click(), complete);
  const input = (name, target, action, complete, watch) =>
    exercise(name, { target, event: "input", watch }, action, complete);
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
        const seed = await control("review-action-scenario", {});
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
        const confirm = page
          .getByRole("dialog")
          .getByRole("button", { name: /^(Resolve|Confirm)$/ });
        if (holdSaves) {
          const reason = "Fictional entry changed before confirming.";
          await page.evaluate(() => {
            window.addEventListener("direct-write-saved", (event) => {
              if (event.detail.path === "review/actions") document.body.dataset.reviewSaved = "yes";
            });
          });
          await page.route(
            base + "api/review/actions",
            (route) =>
              route.fulfill({ json: { changes: [], refused_entries: { [seed.ids[2]]: reason } } }),
            { times: 1 },
          );
          await confirm.click();
          await check("All-refused Review", "refused", async () => {
            await expect(page.locator(".review-notice")).toContainText(reason);
            await expect(
              page.getByRole("dialog").getByRole("status").filter({ hasText: reason }),
            ).toBeVisible();
            await expect(row).toHaveCount(1);
            assert.equal(await page.locator("body").getAttribute("data-review-saved"), null);
          });
        }
        await click("Resolve Review item", confirm, () => expect(row).toHaveCount(0), [
          "[role=dialog] h2",
          ...pending,
        ]);
      });
      if (holdSaves)
        await group("Settle duplicate from its receipt", async () => {
          await quiesce();
          await open("review/");
          const pair = page
            .locator('.review-card[data-kind="duplicate"]')
            .filter({ hasText: "Meadow receipt" });
          const separate = pair.getByRole("button", { name: "These are separate", exact: true });
          const reason = "Fictional pair changed before the decision.";
          const actions = base + "api/review/actions";
          await page.route(
            actions,
            (route) => {
              expectInjectedHttp(page, actions, 409);
              return route.fulfill({ status: 409, json: { detail: reason } });
            },
            { times: 1 },
          );
          await separate.click();
          await check("Separate duplicate", "refused", async () => {
            await expect(page.locator(".review-notice")).toContainText(reason);
            await expect(separate).toBeEnabled();
          });
          await click("Separate duplicate", separate, async () => {
            await expect(page.locator(".review-notice")).toContainText("Marked as separate.");
            await expect(pair).toHaveCount(0);
          });
        });
      if (holdSaves)
        await group("Keep pending from its receipt", async () => {
          await quiesce();
          await open("review/");
          const count = page.locator(".review-count");
          await expect(count).toBeVisible();
          const awaiting = Number.parseInt(await count.innerText(), 10);
          const rows = page.locator(".review-rest-row");
          const first = rows.filter({ has: button("Keep as is") }).first();
          const rowName = await first.locator("strong").innerText();
          const row = rows.filter({ has: page.getByText(rowName, { exact: true }) });
          await row.getByRole("checkbox").check();
          await click("Keep selected as is", button("Keep selected as is"), async () => {
            await expect(row).toHaveCount(0);
            await expect(count).toContainText(`${awaiting - 1} waiting`);
          });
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
        await open("explorer/?month=2026-11" + (holdSaves ? "" : "&entry=" + seed.plain));
        const inspector = page.locator("#transaction-inspector");
        if (holdSaves) {
          const name = "Fictional ledger before Trash";
          const identity = page.locator(".identity:visible");
          await identity.click();
          const settings = dialog("Settings");
          await settings.getByLabel("Name", { exact: true }).fill(name);
          await settings.getByRole("button", { name: "Save changes", exact: true }).click();
          await expect(identity).toContainText(name);
          await expect(page.locator(".data-refresh-notice")).toHaveCount(0);
          if (await settings.count()) await page.keyboard.press("Escape");
          await expect(settings).toHaveCount(0);
          await page.locator('.row-open[title="Willow lunch corrected"]').click();
        }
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
        for (let run = 0; run < (statementOnly ? 3 : 1); run++) {
          if (run) await quiesce();
          // An earlier Queue case leaves editable words that Add can recover beside this file.
          await control("drafts", { persona, empty: true });
          await control("data-refresh", { mode: "wait" });
          await open("add/");
          const upload = page.getByLabel("Upload files", { exact: true });
          await expect(upload).toBeEnabled();
          await expect(words).toHaveValue("");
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
        }
        if (statementOnly) return;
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
        const decisions = await page
          .locator('.statement-checklist select[id^="decision-"]:enabled')
          .evaluateAll((nodes) => nodes.map((node) => node.id));
        for (const decision of decisions.map((id) => page.locator(`[id=${JSON.stringify(id)}]`)))
          await decision.selectOption("pending");
        await control("data-refresh", { mode: "wait" });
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
