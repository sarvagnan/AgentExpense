import { checkUnsettledText, chooseAccount, typeFullPath } from "./account-picker.mjs";
import { checkUsualBar } from "./usual-bar.mjs";
import { runInvestmentRules } from "./investment-rules.mjs";
import { checkSkips } from "./skip-due-date.mjs";
import { checkRulesTable, ruleRow } from "./rules-list.mjs";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { apiGet, ruleOperation, waitDraft, freshRules, networkIdle } from "./idle.mjs";

export async function runRules(args) {
  await args.control("add-clock", { fixed: true });
  try {
    await checkRules(args);
  } finally {
    await args.control("add-clock", {});
  }
}

async function checkRules({
  page,
  base,
  persona,
  width,
  stage,
  expect,
  control,
  go,
  refresh,
  overflow,
  snap,
  record,
  quiesce,
  resetDrafts,
}) {
  await page.clock.install({ time: new Date("2026-11-02T12:00:00Z") });
  const submitted = new Set();
  const get = apiGet(base);
  const clickOp = (button) => ruleOperation(page, button, 180000);
  const wait = (id, state = "added") => waitDraft(expect, get, id, state);
  const reload = async () => {
    await networkIdle(page);
    await page.reload();
    await networkIdle(page);
  };
  await quiesce();
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  const seed = await control("rules", {});
  const byName = async (name) =>
    (await freshRules(expect, get)).rules.find((r) => r.description === name);
  const words = () => page.locator("#expense-words"),
    guess = () => page.getByRole("complementary", { name: "Usual payment" }),
    saved = () => page.getByRole("article", { name: "Added payment" }).first();
  const type = async (text) => {
    await words().fill(text);
    await expect(words()).toHaveValue(text);
    await expect(guess()).toBeVisible();
  };
  // Captures wait for the words check and the live match to settle: Continue is enabled then.
  const settled = async () => {
    await expect(
      page.getByRole("button", { name: /^(Continue|Send to the agent instead)$/ }),
    ).toBeEnabled();
    await page.mouse.move(1, 1);
  };
  const add = async (text, configure = async () => {}) => {
    await type(text);
    await configure();
    await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeEnabled();
    await page.getByRole("button", { name: "Add as usual", exact: true }).click();
    // Words clear at the committed result: 6-8 s after the click on a loaded 2-vCPU box.
    await expect(words()).toHaveValue("", { timeout: 30000 });
    const draft = await expect
      .poll(async () => (await get("drafts?include_added=true")).find((d) => d.text === text)?.id)
      .toBeTruthy()
      .then(async () => (await get("drafts?include_added=true")).find((d) => d.text === text));
    submitted.add(draft.id);
    const result = await wait(draft.id);
    await refresh();
    await expect(page.locator(".just-added-row").first()).toContainText(result.result.description);
    return result;
  };
  await go("add/");
  await expect(words()).toBeEnabled();
  const countPath = join(stage.root, "fake.count");
  const fakeCount = async () => readFile(countPath, "utf8").catch(() => "0");
  const beforeFake = await fakeCount();
  await type("Birch rent 100 " + seed.currency);
  await expect(guess()).toContainText("Matched ‘birch’, ‘rent’");
  await expect(guess()).toContainText(new RegExp("100"));
  // A fixed card: the save bar holds Add as usual, the only primary action, and says what it needs.
  await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeEnabled();
  await settled();
  const bar = page.locator(".add-savebar");
  await expect(bar.locator(".button")).toHaveText("Add as usual");
  await expect(bar.locator("strong")).toHaveText("Birch rent");
  await expect(
    guess().getByRole("button", { name: "Send to the agent instead", exact: true }),
  ).not.toHaveClass(/\bprimary\b/);
  assert.deepEqual(
    await page.locator(".add-page .button.primary").filter({ visible: true }).allInnerTexts(),
    ["Add as usual"],
  );
  await overflow("rule guess");
  await snap("rule-guess");
  // While the suggestions catch up with the ledger, the bar never promises a save.
  const matchCall = /\/api\/rules\/match\?/;
  await page.route(matchCall, async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), fresh: false } });
  });
  await type("Birch rent 100 " + seed.currency + " ");
  await expect(guess().getByRole("status")).toHaveText("Suggestions are catching up.");
  await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeDisabled();
  await expect(bar).toContainText("Not ready yet. The card says why.");
  // Typing on leaves that text in place instead of switching it on every key.
  await bar.evaluate((node) => {
    window.barTexts = new Set();
    new MutationObserver(() => window.barTexts.add(node.innerText)).observe(node, {
      subtree: true,
      childList: true,
      characterData: true,
    });
  });
  await words().pressSequentially("now", { delay: 400 });
  assert.deepEqual(
    (await page.evaluate(() => [...window.barTexts])).filter((text) => text.includes("at once")),
    [],
  );
  await page.unroute(matchCall);
  await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeEnabled();
  await expect(bar).toContainText("Added at once, without the agent.");
  await type("Birch rent 100 " + seed.currency);
  await settled();
  if (width <= 760) {
    const keep = guess().getByLabel("This payment only", { exact: true });
    await checkUsualBar({
      page,
      expect,
      overflow,
      submit: page.getByRole("button", { name: "Add as usual", exact: true }),
      steps: [
        {
          text: "Birch rent 105 " + seed.currency,
          asks: "Choose one option first",
          control: keep,
          choose: () => keep.check(),
        },
        { text: "Birch rent 100 " + seed.currency },
      ],
    });
    await type("Birch rent 100 " + seed.currency);
  }
  await guess().getByRole("button", { name: "Not this", exact: true }).click();
  await expect(guess()).toHaveCount(0);
  await expect
    .poll(
      async () =>
        (await get("drafts")).find((d) => d.text.startsWith("Birch rent"))?.declined_rules,
    )
    .toEqual([seed.rules[0].id]);
  await reload();
  await expect(words()).toHaveValue("Birch rent 100 " + seed.currency);
  await expect(guess()).toHaveCount(0);
  assert.equal(await fakeCount(), beforeFake, "Not this never invokes the fake agent");
  assert.equal((await get("drafts")).filter((d) => d.state !== "editing").length, 0);
  // One shared word is two quiet suggestions, not a pick list; choosing one opens its card.
  await type("Clover");
  await expect(guess()).toContainText("Is this one of your usual payments?");
  await expect(guess().locator(".primary")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Continue", exact: true })).toHaveClass(
    /\bprimary\b/,
  );
  await settled();
  await snap("rule-suggestions");
  await guess().getByRole("button", { name: "Clover lessons", exact: true }).click();
  await expect(guess().getByRole("heading", { name: "Clover lessons", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeEnabled();
  await type("Clover 40 " + seed.currency);
  await guess().getByLabel("Which rule did you mean?").selectOption(seed.rules[1].id);
  await expect(guess()).toContainText("Clover music");
  await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeEnabled();
  await settled();
  await snap("rule-pick-list");
  record("6c2 live typed guess, ranked pick list and durable Not this without submission");
  await resetDrafts({ persona, empty: true });
  await go("add/");
  const first = await add("Birch rent 105 " + seed.currency, async () => {
    const keep = guess().getByLabel("This payment only", { exact: true }),
      update = guess().getByLabel("Update the rule too", { exact: true });
    const submit = page.getByRole("button", { name: "Add as usual", exact: true });
    await expect(keep).not.toBeChecked();
    await expect(update).not.toBeChecked();
    await expect(submit).toBeDisabled();
    await keep.check();
    await expect(submit).toBeEnabled();
    await guess().getByLabel("Payment date").fill("2026-11-12");
    await expect(guess()).toContainText("Date from");
    await expect(keep).not.toBeChecked();
    await expect(update).not.toBeChecked();
    await expect(submit).toBeDisabled();
    await keep.check();
    await settled();
    await snap("rule-amount-this-payment");
  });
  assert.equal((await byName("Birch rent")).postings[0].amount, "100.00");
  await expect(saved()).toContainText("Next due");
  await snap("rule-saved");
  // Open entry keeps the browser's own new-tab clicks, and the new tab shows the entry.
  const open = page.locator(".just-added-row").first().getByRole("link", { name: "Open entry" });
  for (const how of [{ modifiers: ["ControlOrMeta"] }, { button: "middle" }]) {
    const [tab] = await Promise.all([page.context().waitForEvent("page"), open.click(how)]);
    await expect(tab.getByRole("dialog")).toContainText("Birch rent");
    await tab.close();
    await expect(page.getByRole("dialog")).toHaveCount(0);
  }
  const eligibility = await get("entries/" + first.result.entry_id + "/retention");
  const removed = await fetch(
    base + "api/retention/operations/" + crypto.randomUUID().replaceAll("-", ""),
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action: "delete",
        entry_id: first.result.entry_id,
        version: eligibility.version,
      }),
    },
  );
  assert.ok(removed.ok, await removed.clone().text());
  await refresh();
  await expect.poll(async () => (await byName("Birch rent")).date).toBe("2026-11-02");
  await networkIdle(page);
  record(
    "6c2 usual payment commits entry and advance together, this-payment amount, checked Delete and Trash",
  );
  const second = await add("Birch rent 108 " + seed.currency, async () => {
    await guess().getByLabel("Update the rule too", { exact: true }).check();
    await settled();
    await snap("rule-amount-update-rule");
  });
  assert.equal((await byName("Birch rent")).postings[0].amount, "108.00");
  await type("Birch rent 108 " + seed.currency);
  await expect(guess()).toContainText("Already added for");
  await expect(guess().getByRole("link", { name: "View entry" })).toHaveAttribute(
    "href",
    new RegExp(second.result.entry_id),
  );
  await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeDisabled();
  await settled();
  await snap("rule-already-added");
  await words().fill("Birch rent 109 " + seed.currency);
  await guess().getByLabel("Add another anyway", { exact: true }).check();
  await guess().getByLabel("This payment only", { exact: true }).check();
  const [duplicateResponse] = await Promise.all([
    page.waitForResponse((r) => r.url().endsWith("/usual") && r.request().method() === "POST"),
    page.getByRole("button", { name: "Add as usual", exact: true }).click(),
  ]);
  assert.ok(duplicateResponse.ok(), await duplicateResponse.text());
  const duplicate = await duplicateResponse.json();
  await expect(words()).toHaveValue("");
  submitted.add(duplicate.id);
  await wait(duplicate.id);
  await refresh();
  await networkIdle(page);
  await expect(page.locator(".just-added-row").first()).toContainText("Birch rent");
  record("6c2 updating rule amount, duplicate-period disclosure, View entry and explicit override");
  await add("Fable support 15 " + seed.currency, async () => {
    await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeDisabled();
    await guess().getByLabel("Paying account", { exact: true }).selectOption(seed.pay);
    await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toBeEnabled();
    await guess().getByLabel("Use this account from now on", { exact: true }).check();
    await settled();
    await snap("rule-missing-payer");
  });
  assert.equal((await byName("Fable support")).postings.at(-1).account, seed.pay);
  const converted = await add("Lantern journal 10 " + seed.foreign, async () => {
    await expect(guess()).toContainText("Planned conversion");
    await expect(guess()).toContainText("Statement reconciliation will correct it");
    await settled();
    await snap("rule-other-currency");
  });
  assert.equal(converted.result.usual_payment.estimated, true);
  await expect(
    page
      .locator(`.just-added-row[data-result-id="${converted.id}"]`)
      .getByRole("article", { name: "Added payment" }),
  ).toContainText("Added at the planned conversion");
  assert.equal(await fakeCount(), beforeFake, "Every usual addition bypasses the agent");
  record("6c2 missing payer with remember choice and other-currency planned conversion");
  // Normal fake-agent additions expose automatically made and paused follow-ups.
  await words().fill("Pine studio subscription 22 " + seed.currency);
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(words()).toHaveValue("");
  await expect
    .poll(
      async () =>
        (await get("drafts?include_added=true")).find((d) => d.text.startsWith("Pine studio"))
          ?.state,
      { timeout: 180000 },
    )
    .toBe("added");
  await refresh();
  await expect(saved()).toContainText("Made a rule for Pine studio. Monthly");
  // The rule's save status takes room only while it shows.
  await expect(saved().locator(".action-feedback")).toBeHidden();
  await expect(saved().getByRole("button", { name: "Edit rule" })).toBeVisible();
  await snap("rule-automatic-made");
  await clickOp(saved().getByRole("button", { name: "Don’t make a rule", exact: true }));
  await expect(saved().getByRole("button", { name: "Don’t make a rule", exact: true })).toHaveCount(
    0,
  );
  assert.equal((await byName("Pine studio")).lifecycle, "removed");
  const pine = (await get("drafts?include_added=true")).find((d) =>
    d.text.startsWith("Pine studio"),
  );
  submitted.add(pine.id);
  assert.ok(pine.result.entry_id);
  await control("rule-agent", {});
  await words().fill("Cedar archive payment 20 " + seed.currency);
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(words()).toHaveValue("");
  await expect
    .poll(
      async () =>
        (await get("drafts?include_added=true")).find((d) => d.text.startsWith("Cedar archive"))
          ?.state,
      { timeout: 180000 },
    )
    .toBe("added");
  await refresh();
  submitted.add(
    (await get("drafts?include_added=true")).find((d) => d.text.startsWith("Cedar archive")).id,
  );
  await expect(saved()).toContainText("Resume Cedar archive?");
  await snap("rule-resume-match");
  await clickOp(saved().getByRole("button", { name: "Resume", exact: true }));
  await expect.poll(async () => (await byName("Cedar archive")).lifecycle).toBe("active");
  record("6c2 normal additions offer Edit rule, Don’t make a rule and Resume paused match");
  await go("forecast/?section=rules");
  await expect(page.getByRole("button", { name: "New rule", exact: true })).toBeEnabled();
  const row = (name) => ruleRow(page, name);
  await expect(row("Birch rent")).toBeVisible();
  await expect(row("Birch rent").locator(".rule-status")).toHaveText("On track");
  await expect(row("Fern rent").locator(".rule-status")).toHaveText("Already paid");
  await expect(row("Hawthorn dues").locator(".rule-status")).toHaveText("Due");
  await expect(row("Iris cover").locator(".rule-status")).toHaveText("Overdue");
  await expect(row("Juniper ended").locator(".rule-status")).toHaveText("Ended");
  await expect(row("Iris cover")).toContainText("Made automatically");
  await expect(row("Iris cover")).toContainText("Weekly review proposes removal");
  await snap("rules-statuses");
  await clickOp(row("Iris cover").getByRole("button", { name: "Keep", exact: true }));
  await expect(row("Iris cover")).not.toContainText("Weekly review proposes removal");
  const locale = { asha: "en-IN", empty: "en-US", jordan: "en-US", sam: "en-GB" }[persona];
  await checkSkips({ page, expect, go, get, reload, snap, record, stage, overflow, locale });
  await clickOp(row("Hawthorn dues").getByRole("button", { name: "Pause", exact: true }));
  await expect(row("Hawthorn dues").locator(".rule-status")).toHaveText("Paused");
  await snap("rules-paused");
  await clickOp(row("Hawthorn dues").getByRole("button", { name: "Resume", exact: true }));
  await expect(row("Hawthorn dues").locator(".rule-status")).toHaveText("Due");
  await clickOp(row("Hawthorn dues").getByRole("button", { name: "End", exact: true }));
  await expect(row("Hawthorn dues").locator(".rule-status")).toHaveText("Ended");
  await clickOp(row("Hawthorn dues").getByRole("button", { name: "Restore", exact: true }));
  await expect(row("Hawthorn dues").locator(".rule-status")).toHaveText("Due");
  await clickOp(
    row("Fern rent").getByRole("button", { name: "Move past last payment", exact: true }),
  );
  await expect(row("Fern rent").locator(".rule-status")).toHaveText("On track");
  // The owner chooses which due date a saved payment covers, and can change it.
  const matching = page.getByRole("dialog", { name: "Match a saved payment", exact: true });
  const matchButton = row("Fern rent").getByRole("button", {
    name: "Match saved payment",
    exact: true,
  });
  const shown = (year, month) =>
    new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", year: "numeric" }).format(
      new Date(year, month - 1, 1, 12),
    );
  const [november, december, january] = [shown(2026, 11), shown(2026, 12), shown(2027, 1)];
  const cover = async (due, next, action, shot) => {
    // From the keyboard: Safari on a Mac gives a clicked button no focus to return to.
    // The list may still be drawing the last change, which replaces the button.
    await expect(async () => {
      if (!(await matching.isVisible())) await matchButton.press("Enter");
      await expect(matching).toBeVisible({ timeout: 2000 });
    }).toPass({ timeout: 30000 });
    await matching.getByRole("radio", { name: /Fern rent/ }).check();
    await matching.getByRole("radio", { name: new RegExp("^" + due) }).check();
    await expect(matching.getByRole("status")).toContainText("Next due becomes " + next);
    await page.mouse.move(1, 1);
    await snap(shot);
    await matching.getByRole("button", { name: action, exact: true }).click();
    await expect(matching).toHaveCount(0, { timeout: 180000 });
    await expect(matchButton).toBeFocused();
    await expect(row("Fern rent")).toContainText(next);
  };
  await cover(december, january, "Link payment", "rules-match-later");
  await cover(november, december, "Move payment", "rules-match-move");
  record("Saved payment matched to a later due date, then moved back");
  await clickOp(row("Juniper ended").getByRole("button", { name: "Remove", exact: true }));
  await expect(row("Juniper ended").locator(".rule-status")).toHaveText("Removed");
  record(
    "6c2 Rules lifecycle statuses, Keep proposal, pause/resume, end/restore, stale catch-up and remove",
  );
  await row("Hawthorn dues").getByRole("button", { name: "Edit rule", exact: true }).click();
  const editor = () => page.getByRole("dialog", { name: "Edit rule", exact: true });
  await editor().getByLabel("Description", { exact: true }).fill("Hawthorn annual dues");
  await editor()
    .getByLabel("Amount (" + seed.currency + ")", { exact: true })
    .fill("32.50");
  await editor().getByLabel("Schedule", { exact: true }).selectOption("year");
  await editor().getByLabel("Next date", { exact: true }).fill("2026-12-02");
  await snap("rules-edit");
  await clickOp(editor().getByRole("button", { name: "Save rule", exact: true }));
  await expect(editor()).toHaveCount(0);
  await expect(row("Hawthorn annual dues")).toContainText("Yearly");
  await checkRefusedEdit({
    page,
    base,
    expect,
    row,
    editor,
    clickOp,
    snap,
    overflow,
    record,
    seed,
  });
  await row("Lantern journal").getByRole("button", { name: "Edit rule", exact: true }).click();
  const posting = (n) => editor().getByRole("group", { name: "Posting " + n, exact: true });
  await expect(posting(1).getByLabel("Cost covers", { exact: true })).toHaveValue("total");
  // accounts are named as in the rest of the app; the path stays in the tooltip.
  for (const n of [1, 2]) {
    const account = posting(n).getByLabel("Account", { exact: true });
    assert.doesNotMatch(
      await account.inputValue(),
      /^(Expenses|Assets|Liabilities|Income|Equity):/,
    );
    assert.match(await account.getAttribute("title"), /:/);
  }
  const saveRule = editor().getByRole("button", { name: "Save rule", exact: true });
  await posting(1).getByLabel("Cost amount", { exact: true }).fill("13");
  await expect(editor().getByText(/Paid amounts fall short by .*1\.00/)).toBeVisible();
  await expect(saveRule).toBeDisabled();
  await posting(2).getByLabel("Amount", { exact: true }).fill("-13");
  const sources = editor().getByRole("region", { name: "Sources", exact: true });
  await sources.getByLabel("Describe a source", { exact: true }).fill("Subscription page, plan A");
  await page.keyboard.press("Enter");
  await expect(sources.getByRole("listitem")).toContainText("Subscription page, plan A");
  await snap("rules-complex-edit");
  await clickOp(saveRule);
  await expect(editor()).toHaveCount(0);
  const lantern = await byName("Lantern journal");
  assert.deepEqual(lantern.evidence, ["Subscription page, plan A"]);
  assert.deepEqual(
    [lantern.postings[0].cost.amount, lantern.postings[1].amount],
    ["13.00", "-13.00"],
  );
  const newRuleButton = page.getByRole("button", { name: "New rule", exact: true });
  await expect(newRuleButton.locator("svg.icon")).toBeVisible();
  await newRuleButton.click();
  const newRule = page.getByRole("dialog", { name: "New rule", exact: true });
  await newRule.getByLabel("Description", { exact: true }).fill("Kestrel club");
  await newRule.getByLabel("Amount", { exact: true }).fill("16.25");
  await chooseAccount(newRule.getByLabel("Paying account", { exact: true }), seed.pay);
  const category = newRule.getByRole("combobox", { name: "Category or investment", exact: true });
  await chooseAccount(category, "Expenses:Rule Workflow:Clover music");
  await newRule.getByLabel("Next date", { exact: true }).fill("2026-12-03");
  await checkUnsettledText({
    field: category,
    expect,
    save: newRule.getByRole("button", { name: "Save rule", exact: true }),
    overflow,
  });
  await expect(newRule).toBeVisible();
  await typeFullPath({ field: category, expect, path: "Expenses:Rule Workflow:Juniper ended" });
  await newRule.getByLabel("Next date", { exact: true }).fill("2026-12-03");
  await expect(category).toHaveValue("Rule Workflow › Juniper ended");
  await expect(category).toHaveAttribute("title", "Expenses:Rule Workflow:Juniper ended");
  assert.equal(
    await newRule
      .locator(".rule-amount-choice")
      .evaluate((node) => getComputedStyle(node).borderTopStyle),
    "none",
    "The Amount group has no fieldset box",
  );
  await page.mouse.move(1, 1);
  await snap("rules-new");
  await expect(newRule.locator('input[inputmode="decimal"]')).toHaveValue("16.25");
  await clickOp(newRule.getByRole("button", { name: "Save rule", exact: true }));
  await expect(newRule).toHaveCount(0);
  await expect(row("Kestrel club")).toBeVisible();
  const suggestions = page.getByRole("region", { name: "Suggested rules" });
  await expect(suggestions).toContainText("Mallow workshop");
  await snap("rules-suggested");
  await clickOp(
    suggestions
      .locator("article")
      .filter({ has: page.getByRole("heading", { name: "Mallow workshop", exact: true }) })
      .getByRole("button", { name: "Confirm rule", exact: true }),
  );
  await expect(row("Mallow workshop")).toBeVisible();
  await clickOp(
    suggestions
      .locator("article")
      .filter({ has: page.getByRole("heading", { name: "Olive workshop", exact: true }) })
      .getByRole("button", { name: "Dismiss", exact: true }),
  );
  await expect(suggestions).not.toContainText("Olive workshop");
  await reload();
  await expect(suggestions).not.toContainText("Olive workshop");
  await overflow("Rules");
  if (width > 1100) await checkRulesTable({ page, expect, reload, overflow, record });
  await page.setViewportSize({ width: 320, height: 915 });
  await overflow("Rules at 320px");
  await page.setViewportSize({ width, height: width > 760 ? 1000 : 915 });
  record(
    "6c2 edit simple and complex rules, New rule, confirm/durably dismiss suggestions, responsive Rules",
  );
  // Health returns an offline state without inventing network errors.
  await page.route("**/api/health", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: '{"ok":false}' }),
  );
  await reload();
  await expect(page.getByText("Rules are read-only here.", { exact: false })).toContainText(
    "Reconnect",
  );
  await expect(page.getByRole("button", { name: "New rule", exact: true })).toBeDisabled();
  await expect(
    row("Kestrel club").getByRole("button", { name: "Edit rule", exact: true }),
  ).toBeDisabled();
  await snap("rules-offline");
  record("6c2 built host Rules remain readable with changes disabled without server");
  const audit = await stage.audit();
  assert.ok(audit.some((r) => r.draft_id === first.id && r.usual_payment));
  assert.ok(
    audit.some(
      (r) => r.retention_action === "deleted" && r.selected.includes(first.result.entry_id),
    ),
  );
  assert.ok(audit.some((r) => r.usual_payment?.another_anyway));
  assert.ok(audit.some((r) => r.rule_action === "kept"));
  assert.ok(
    audit.some((r) => r.rule_action === "removed" && r.rule_changes.some((c) => c.before === null)),
  );
  const completed = (await get("drafts?include_added=true")).filter((d) => !d.trashed_at);
  // Looking at an already-paid usual card can autosave an unsent composer copy.
  // It is not a submitted payment: check every submitted ID, and never mistake
  // an editing draft for an unfinished financial write during fixture cleanup.
  for (const id of submitted)
    assert.equal((await get("drafts/" + id)).state, "added", `Submitted payment ${id} settled`);
  const unsent = completed.filter((d) => d.state === "editing" && !submitted.has(d.id));
  assert.ok(
    unsent.every((d) => !d.result && !d.audit_pending),
    "Unsent composer copies have no saved result or pending audit",
  );
  const unsettled = completed.filter(
    (d) =>
      (d.state !== "editing" || submitted.has(d.id)) && (d.state !== "added" || d.audit_pending),
  );
  assert.deepEqual(
    unsettled.map((d) => [d.state, d.text, !!d.audit_pending]),
    [],
    "Every submitted write settled before fixture reset",
  );
  await quiesce({ writesSettled: true });
  await page.unroute("**/api/health");
  await control("reset-review", {});
  await resetDrafts({ persona, empty: true });
  await runInvestmentRules({
    page,
    persona,
    expect,
    control,
    go,
    overflow,
    snap,
    record,
    quiesce,
    resetDrafts,
  });
  {
    const { currency } = await control("varying", {}),
      typed = `Hearth Energy 125.25 ${currency}`,
      query = new URLSearchParams({ text: typed, today: "2026-11-02", currency });
    await go("add/");
    await freshRules(expect, get);
    await expect.poll(async () => (await get("rules/match?" + query)).fresh ?? true).toBe(true);
    const writer = spawn("python3", [
      "-c",
      'import fcntl, sys; lock = open(sys.argv[1], "ab"); fcntl.flock(lock, fcntl.LOCK_EX); print("locked", flush=True); sys.stdin.read()',
      join(stage.ledger, ".lock"),
    ]);
    const closed = once(writer, "close");
    try {
      const [signal] = await Promise.race([once(writer.stdout, "data"), closed]);
      assert.equal(String(signal).trim(), "locked");
      await words().fill(typed);
      await guess()
        .getByLabel(/^Paid /)
        .check();
      await expect(page.getByRole("button", { name: /^Paid / })).toBeEnabled();
      await guess().getByLabel("Bill only. Not paid yet", { exact: true }).check();
      await expect(page.getByRole("button", { name: "Save bill", exact: true })).toBeEnabled();
    } finally {
      writer.stdin.end();
      await closed;
    }
    await words().fill("");
    record("An unrelated writer leaves Usual and Save bill enabled on a valid cache");
  }
}

/** Another tab saves a rule while its editor is open: the typing goes on from the new rule. */
async function checkRefusedEdit({
  page,
  base,
  expect,
  row,
  editor,
  clickOp,
  snap,
  overflow,
  record,
  seed,
}) {
  const amount = (dialog) => dialog.getByLabel(`Amount (${seed.currency})`, { exact: true });
  const edit = (list) => list.getByRole("button", { name: "Edit rule", exact: true }).click();
  const open = async () => {
    await edit(row("Hawthorn annual dues"));
    await editor().getByLabel("Description", { exact: true }).fill("Hawthorn yearly dues");
  };
  await open();
  const other = await page.context().newPage();
  await other.clock.install({ time: new Date("2026-11-02T12:00:00Z") });
  await other.goto(base + "forecast/?section=rules");
  await edit(ruleRow(other, "Hawthorn annual dues"));
  const otherEditor = other.getByRole("dialog", { name: "Edit rule", exact: true });
  await amount(otherEditor).fill("41.00");
  await ruleOperation(other, otherEditor.getByRole("button", { name: "Save rule" }), 180000);
  await expect(otherEditor).toHaveCount(0);
  await other.close();
  await page.route(
    "**/api/rules/operations/*",
    async (route) => {
      expectInjectedHttp(page, route.request().url(), 409);
      await route.continue();
    },
    { times: 1 },
  );
  await editor().getByRole("button", { name: "Save rule", exact: true }).click();
  const notice = editor()
    .getByRole("status")
    .filter({ hasText: "This rule changed after you opened it" });
  await expect(notice).toBeVisible();
  await expect(notice).toBeFocused();
  await expect(notice).toContainText("Amount");
  await expect(notice).toContainText("41");
  await expect(editor().getByLabel("Description", { exact: true })).toHaveValue(
    "Hawthorn yearly dues",
  );
  await overflow("Changed rule notice");
  await snap("rules-changed-notice");
  await notice.getByRole("button", { name: "Keep my edits", exact: true }).click();
  await expect(notice).toHaveCount(0);
  await expect(amount(editor())).toHaveValue("41.00");
  await clickOp(editor().getByRole("button", { name: "Save rule", exact: true }));
  await expect(editor()).toHaveCount(0);
  await expect(row("Hawthorn yearly dues")).toContainText("41.00");
  record("A rule changed elsewhere shows what changed, and the open edit saves on top of it");
}
