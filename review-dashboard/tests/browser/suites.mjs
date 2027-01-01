import { chooseAccount } from "./account-picker.mjs";
import { openPanel, runOwnerSettings } from "./settings.mjs";
import { responseSummary, watchResponses } from "./visible-response.mjs";
import { runWeeklyReview, runWeeklyReviewIssue } from "./weekly-review.mjs";
import { runChartSizing } from "./chart-sizing.mjs";
import { runInvestmentRules } from "./investment-rules.mjs";
import { runUiIntent } from "./ui-intent.mjs";
import { consumeInjected422 } from "./expected-errors.mjs";
import { runImmediateActions } from "./immediate-actions.mjs";
import { benignConsole } from "./console-filter.mjs";
import { runRetention } from "./retention.mjs";
import { measureContrast, runViewCaptures } from "./capture.mjs";
import { runAccountGroups, runAccountTotals } from "./account-groups.mjs";
import { runFirstRun } from "./first-run.mjs";
import { runStatementPoll } from "./statement-poll.mjs";
import { runViewTiming } from "./view-timing.mjs";
import { runExplorerSearch } from "./explorer-search.mjs";
import { runVarying } from "./varying.mjs";
import { runPaymentMatches } from "./payment-matches.mjs";
import { runAgentSignIn } from "./agent-sign-in.mjs";
import { runUpdateNotice } from "./update-notice.mjs";
import { runConfirmedBalances } from "./confirmed-balances.mjs";
import { runChangeSets } from "./change-sets.mjs";
import { runFixInWords, runOwnerTools } from "./fix-in-words.mjs";
import { runLedgerCheck } from "./ledger-check.mjs";
import { runLightSave } from "./light-save.mjs";
import { runAdd } from "./add.mjs";
import { runAddPages } from "./add-pages.mjs";
import { runAttachments } from "./attachments.mjs";
import { runCorrections } from "./corrections.mjs";
import { runRules } from "./rules.mjs";
import { runFinish } from "./finish.mjs";
import { runQueueStop } from "./queue-stop.mjs";
import { runReaderWorkflows } from "./readers.mjs";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { runReview } from "./review.mjs";
import { runWorkflows } from "./workflows.mjs";
import { gzipSync } from "node:zlib";
import { apiGet, networkIdle, trackRequests } from "./idle.mjs";
import { ruleRow } from "./rules-list.mjs";

const profiled = (run) => (tools, timed) => timed(run.name, () => run(tools));
const weeklyReview = (tools, timed) =>
  timed("runWeeklyReview", async () => {
    await runWeeklyReview(tools);
    await runWeeklyReviewIssue(tools);
  });
const attachmentsQueue = (tools) => runAttachments({ ...tools, queueOnly: true });
const chartSizing = (tools) => tools.persona !== "empty" && runChartSizing(tools);
const ashaDesktop = ({ persona, theme, width }) =>
  persona === "asha" && theme === "light" && width === 1440;
const afterLedgerCheck = [
  runImmediateActions,
  runLightSave,
  runRetention,
  runViewTiming,
  runExplorerSearch,
  runAccountGroups,
  runVarying,
  runFirstRun,
];
const areaC = [
  runViewCaptures,
  runFinish,
  runRules,
  runCorrections,
  runConfirmedBalances,
  runRetention,
  runAccountGroups,
  runVarying,
].map(profiled);
const fullSuites = [
  profiled(runViewCaptures),
  profiled(runReview),
  weeklyReview,
  ...[runWorkflows, runFinish, runReaderWorkflows, runRules].map(profiled),
  runAttachments,
  profiled(runAdd),
  runAddPages,
  runUiIntent,
  ...[
    runCorrections,
    runConfirmedBalances,
    runLedgerCheck,
    runImmediateActions,
    runLightSave,
    runChangeSets,
    runFixInWords,
    runOwnerTools,
    runRetention,
  ].map(profiled),
  (tools, timed) => ashaDesktop(tools) && profiled(runStatementPoll)(tools, timed),
  (tools, timed) => ashaDesktop(tools) && profiled(runQueueStop)(tools, timed),
  profiled(runViewTiming),
  profiled(runExplorerSearch),
  profiled(runAccountGroups),
  (tools, timed) => ashaDesktop(tools) && profiled(runAccountTotals)(tools, timed),
  profiled(runVarying),
  profiled(runPaymentMatches),
  profiled(runFirstRun),
];

export const focusedSuites = {
  "account-groups": { runs: [profiled(runAccountGroups)], trace: true, recordErrors: true },
  "account-totals": { runs: [runAccountTotals] },
  add: { runs: [runAttachments, profiled(runAdd)], trace: true },
  "area-c": { shell: true, runs: areaC, trace: true, recordErrors: true },
  "add-pages": { runs: [runAddPages], trace: true, recordErrors: true },
  attachments: { runs: [runAttachments], trace: true },
  "attachments-queue": { runs: [attachmentsQueue], trace: true },
  "change-sets": { runs: [runChangeSets], recordErrors: true },
  "chart-sizing": { runs: [chartSizing], trace: true },
  cleanup: { runs: [runCleanup], checkErrors: false, saveCheckpoint: false },
  "clear-intent": {
    shell: true,
    runs: [
      ...areaC,
      profiled(runUiIntent),
      profiled(runLedgerCheck),
      (tools, timed) => timed("runAttachmentsQueue", () => attachmentsQueue(tools)),
    ],
    trace: true,
    recordErrors: true,
  },
  "confirmed-balances": { runs: [runConfirmedBalances], recordErrors: true },
  corrections: { runs: [profiled(runCorrections)], trace: true },
  "explorer-search": { runs: [runExplorerSearch], trace: true, recordErrors: true },
  finish: { runs: [profiled(runFinish)], trace: true },
  "first-run": { runs: [profiled(runFirstRun)], trace: true, recordErrors: true },
  "fix-in-words": { runs: [runFixInWords, runOwnerTools], recordErrors: true },
  immediate: { runs: [runImmediateActions], saveCheckpoint: false },
  "investment-rules": { runs: [runInvestmentRules] },
  "ledger-check": { runs: [profiled(runLedgerCheck)], recordErrors: true },
  "light-save": { runs: [runLightSave], saveCheckpoint: false },
  "owner-settings": { runs: [runOwnerSettings] },
  "payment-matches": { runs: [runPaymentMatches], recordErrors: true },
  "post-add": {
    runs: [runCorrections, runConfirmedBalances, runLedgerCheck, ...afterLedgerCheck],
    trace: true,
  },
  "post-direct": { runs: afterLedgerCheck, trace: true },
  "post-ledger-check": { runs: afterLedgerCheck, trace: true },
  "queue-stop": { runs: [runQueueStop], trace: true, recordErrors: true },
  readers: { runs: [profiled(runReaderWorkflows)], trace: true },
  retention: { runs: [runRetention], trace: true },
  review: { runs: [profiled(runReview)], trace: true },
  rules: { runs: [profiled(runRules)], trace: true },
  shell: { shell: true, trace: true, recordErrors: true },
  "statement-poll": { runs: [runStatementPoll], trace: true },
  "store-saves": { storeSaves: true },
  "ui-intent": { runs: [runUiIntent], trace: true },
  "update-notice": { runs: [runUpdateNotice, runAgentSignIn], recordErrors: true },
  varying: { runs: [runVarying], recordErrors: true },
  "view-timing": { runs: [runViewTiming], trace: true },
  views: { runs: [profiled(runViewCaptures)], trace: true, recordErrors: true },
  "weekly-review": { runs: [runWeeklyReview, runWeeklyReviewIssue], trace: true },
  workflows: { runs: [weeklyReview, profiled(runWorkflows)], trace: true },
};

export function validateBrowserFocus(focus) {
  if (!focus) return;
  assert.ok(
    Object.hasOwn(focusedSuites, focus),
    `Unknown BROWSER_FOCUS ${JSON.stringify(focus)}. Choose one of: ${Object.keys(focusedSuites).join(", ")}`,
  );
}

async function runCleanup({ page, expect, go }) {
  await go("add/");
  await expect(page.getByRole("heading", { name: "Add", exact: true })).toBeVisible();
  console.log("CLEANUP_BROWSER_READY");
  if (process.env.BROWSER_CLEANUP_PROBE === "term") await new Promise(() => {});
  assert.notEqual(
    process.env.BROWSER_CLEANUP_PROBE,
    "fail",
    "Deliberate test-root cleanup failure",
  );
}

const routes = [
  "add",
  "queue",
  "review",
  "explorer",
  "atlas",
  "journal",
  "forecast",
  "account-summary",
  "statements",
];
const labels = ["Add", "Queue", "Review", "Explorer", "Atlas", "Journal", "Forecast", "Accounts"];
const sizes = [
  { width: process.env.BROWSER_CASE?.endsWith("-1280") ? 1280 : 1440, height: 1000 },
  { width: 412, height: 915 },
];
const locale = { asha: "en-IN", jordan: "en-US", sam: "en-GB", empty: "en-US" };
const zone = {
  asha: "Asia/Kolkata",
  jordan: "America/Chicago",
  sam: "Europe/Berlin",
  empty: "America/Chicago",
};

export async function fixtureContext(browser, persona, theme, viewport) {
  const context = await browser.newContext({
    viewport,
    colorScheme: theme,
    locale: locale[persona],
    timezoneId: zone[persona],
    reducedMotion: "reduce",
    acceptDownloads: true,
  });
  await context.addInitScript((value) => {
    if (location.protocol === "http:" || location.protocol === "https:")
      localStorage.setItem("ledger-appearance", value);
  }, theme);
  return context;
}

export async function runSuite({
  browser,
  engine,
  stage,
  expect,
  results,
  capture,
  checkpoint = async () => {},
  themes = ["light", "dark"],
}) {
  const { base, persona } = stage;
  const focus = process.env.BROWSER_FOCUS;
  validateBrowserFocus(focus);
  const selection = focus
    ? focusedSuites[focus]
    : { shell: true, storeSaves: true, runs: fullSuites, trace: true, recordErrors: true };
  // macOS WebKit follows the system keyboard-access preference. Option-Tab
  // includes links and buttons even when full keyboard access is off.
  const shellTab = engine === "webkit" && process.platform === "darwin" ? "Alt+Tab" : "Tab";
  const initialManifest = await stage.json("ledger.json");
  const initialAccounts = await stage.text("data/accounts.json");
  const originalExpenses = await stage.text("data/expenses/2026.json");
  const money = (value, currency) =>
    new Intl.NumberFormat(locale[persona], {
      style: "currency",
      currency,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(value);
  const control = async (path, body) => {
    const response = await fetch(base + "__test/" + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    assert.ok(response.ok, `${path}: ${await response.clone().text()}`);
    return response.json();
  };
  for (const theme of themes)
    for (const size of sizes) {
      const { width, height } = size;
      if (process.env.BROWSER_CASE && process.env.BROWSER_CASE !== `${theme}-${width}`) continue;
      const context = await fixtureContext(browser, persona, theme, size);
      const responses = process.env.BROWSER_TIMING === "1" ? await watchResponses(context) : null;
      // WebKit trace screenshots capture through macOS WindowServer, which holds the surfaces while
      // the display sleeps until it aborts and ends the login session (microsoft/playwright#43066).
      await context.tracing.start({
        screenshots: engine !== "webkit" && process.env.TRACE_SCREENSHOTS !== "0",
        snapshots: true,
      });
      stage.activeContext = context;
      stage.activeCase = `${engine}-${theme}-${width}`;
      const page = await context.newPage(),
        errors = [];
      trackRequests(page);
      // ae-3zy: WebKit logs a harmless save-progress request cancelled by page departure.
      const cancelledSaveProgress = (text) =>
        engine === "webkit" &&
        text.includes("/api/save-progress?") &&
        text.endsWith("due to access control checks.");
      page.on("pageerror", (error) => {
        if (!cancelledSaveProgress(error.message)) errors.push(error.message);
      });
      page.on("console", (message) => {
        const text = message.text();
        if (
          message.type() === "error" &&
          !consumeInjected422(page, message) &&
          !benignConsole(text) &&
          !cancelledSaveProgress(text)
        )
          errors.push(text + (message.location()?.url ? ` (${message.location().url})` : ""));
      });
      // BROWSER_NET_LOG=1: log API requests that failed, answered >= 400 or took over 3 s (the
      // page's own save-progress holds and aborts excepted), and those open when a case fails.
      const openApi = new Map(),
        netLog = process.env.BROWSER_NET_LOG === "1";
      const netEntry = (request, started) => ({
        method: request.method(),
        url: request.url().slice(base.length),
        ms: Math.round(performance.now() - started),
      });
      if (netLog) {
        const done = (request, outcome) => {
          const started = openApi.get(request);
          if (!openApi.delete(request)) return;
          const entry = { ...netEntry(request, started), outcome, at: new Date().toISOString() };
          const progress = entry.url.startsWith("api/save-progress");
          if (outcome >= 400 || (!progress && (typeof outcome === "string" || entry.ms > 3000)))
            console.log("NET " + JSON.stringify(entry));
        };
        page.on("request", (request) => {
          if (request.url().startsWith(base + "api/")) openApi.set(request, performance.now());
        });
        page.on("requestfinished", async (request) =>
          done(request, (await request.response().catch(() => null))?.status() ?? 0),
        );
        page.on("requestfailed", (request) =>
          done(request, "failed: " + request.failure()?.errorText),
        );
      }
      await page.route("**/*", (route) => {
        const url = route.request().url();
        return url.startsWith(base) || url.startsWith("blob:") || url.startsWith("data:")
          ? route.continue()
          : route.abort("blockedbyclient");
      });
      const idleUrl = new URL("/__test/fixture-idle", base).href;
      await page.route(idleUrl, (route) =>
        route.fulfill({
          contentType: "text/html",
          body: "<!doctype html><title>Fixture idle</title>",
        }),
      );
      const record = (name) => {
        results.push({ persona, engine, theme, width, test: name, pass: true });
        console.log(`  PASS ${persona} ${engine} ${theme} ${width}: ${name}`);
      };
      const commits = async () => (await stage.lastChange()).number;
      const timed = async (name, run) => {
        if (process.env.BROWSER_PROFILE !== "1") return run();
        const before = await commits(),
          started = performance.now();
        try {
          return await run();
        } finally {
          console.log(
            "SUITE_TIMING " +
              JSON.stringify({
                persona,
                engine,
                theme,
                width,
                name,
                seconds: (performance.now() - started) / 1000,
                commits: (await commits()) - before,
              }),
          );
        }
      };
      const snap = (state, { target = page, ...options } = {}) =>
        capture(target, { state, theme, width, height, ...options });
      const go = async (route) => {
        await networkIdle(page);
        await page.goto(base + route);
        await page.locator(".content h1").first().waitFor();
        await expect(page.locator(".loading-state")).toHaveCount(0);
        await networkIdle(page);
      };
      const overflow = async (label) => {
        // On overflow, name the outermost elements reaching past the viewport, so a failure says where.
        const value = await page.evaluate(() => {
          const width = innerWidth,
            wide =
              document.documentElement.scrollWidth > width + 1 ||
              document.body.scrollWidth > width + 1;
          const past = wide
            ? [...document.body.querySelectorAll("*")]
                .filter(
                  (node) =>
                    node.getBoundingClientRect().right > width + 1 &&
                    !(
                      node.parentElement &&
                      node.parentElement.getBoundingClientRect().right > width + 1
                    ),
                )
                .slice(0, 5)
                .map(
                  (node) =>
                    `${node.tagName.toLowerCase()}.${[...node.classList].join(".")} ${Math.round(node.getBoundingClientRect().width)}px`,
                )
            : [];
          return {
            width,
            html: document.documentElement.scrollWidth,
            body: document.body.scrollWidth,
            ...(past.length ? { past } : {}),
          };
        });
        assert.ok(
          value.html <= value.width + 1 && value.body <= value.width + 1,
          `${label}: horizontal overflow ${JSON.stringify(value)}`,
        );
      };
      // Firefox's protocol converts rectangle endpoints separately and can report
      // 43.999969px for a rendered 44px control at a fractional screen position.
      const emptyTargets = async () => {
        if (page.viewportSize().width >= 760) return;
        const heights = await page
          .locator(".empty .button.primary")
          .evaluateAll((nodes) => nodes.map((node) => node.getBoundingClientRect().height));
        for (const height of heights)
          assert.ok(
            height >= 44,
            `Empty-view primary actions have a 44px phone touch target: ${height}px at ${page.url()}`,
          );
      };
      const refresh = async () => {
        await page.evaluate(() => window.dispatchEvent(new Event("drafts-changed")));
      };
      const quiesce = async ({ writesSettled = false } = {}) => {
        if (page.url().startsWith(base)) {
          // Fixture deletion must not manufacture a missing composer recovery ID.
          // An accepted worker can finish between its result polls. Network idle
          // alone cannot retire recovery: its completion can publish it again.
          await expect(
            page.locator(
              '[data-action-path][data-action-state="queued"],[data-action-path][data-action-state="saving"],[data-action-path][data-action-state="waiting"]',
            ),
          ).toHaveCount(0);
          if (!writesSettled) await networkIdle(page);
          // Unload first so a late Add autosave cannot repopulate recovery after clearing it.
          await page.goto(idleUrl);
          await page.evaluate(() => {
            localStorage.removeItem("ledger-add-v1");
            for (const key of Object.keys(sessionStorage))
              if (
                key === "ledger-add-v1" ||
                key.startsWith("ledger-add-visit-") ||
                key.startsWith("ledger-form-") ||
                key.startsWith("ledger-direct-writes-")
              )
                sessionStorage.removeItem(key);
          });
        }
      };
      const resetDrafts = async (body) => {
        await quiesce();
        return control("drafts", body);
      };
      const settingsButton = () => page.getByRole("button", { name: "Settings", exact: true });
      const openSettings = async () => {
        await openPanel(page);
        await expect(page.getByRole("dialog", { name: "Settings", exact: true })).toBeVisible();
        await expect(page.getByLabel("Name", { exact: true })).toBeFocused();
      };
      const closeDialog = async () => {
        await page.keyboard.press("Escape");
        await expect(page.getByRole("dialog")).toHaveCount(0);
      };
      const tools = {
        browser,
        page,
        base,
        persona,
        engine,
        theme,
        width,
        height,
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
        money,
      };
      const runStoreSaves = async () => {
        const api = apiGet(base);
        if (focus) {
          for (const route of routes) {
            await go(route + "/");
            await overflow(route);
          }
          record("Saves: every route renders from the committed store");
        } else {
          await go("statements/");
        }
        const before = await api("settings"),
          limits = await api("settings/retention"),
          weekly = await api("review/weekly?limit=1");
        const saveSettings = async (name, currency, deleteDays, enabled) => {
          await openSettings();
          await page.getByLabel("Name", { exact: true }).fill(name);
          await page.getByLabel("Main currency", { exact: true }).selectOption(currency);
          const submit = async () => {
            await page.getByRole("button", { name: "Save changes", exact: true }).click();
            await expect(page.getByRole("dialog")).toHaveCount(0, { timeout: 120000 });
          };
          await submit();
          await openPanel(page, "schedule");
          await page.getByLabel("Run a review every week").setChecked(enabled);
          await submit();
          await openPanel(page, "retention");
          await page
            .getByLabel("Delete an entry", { exact: true })
            .selectOption(String(deleteDays));
          await page.getByRole("button", { name: "Save changes", exact: true }).click();
          await expect(page.getByRole("dialog")).toHaveCount(0, { timeout: 120000 });
        };
        const deleteDays = limits.delete_days === 30 ? 14 : 30; // Delete limits only change which entries can be deleted.
        const currency = before.currency === "EUR" ? "USD" : "EUR";
        const expensesBeforeSettings = await stage.text("data/expenses/2026.json");
        await saveSettings(before.name + " Test", currency, deleteDays, !weekly.enabled);
        const saved = await api("settings");
        assert.equal(saved.name, before.name + " Test");
        assert.equal(saved.currency, currency);
        assert.equal((await api("settings/retention")).delete_days, deleteDays);
        assert.equal((await api("review/weekly?limit=1")).enabled, !weekly.enabled);
        assert.equal(await stage.text("data/expenses/2026.json"), expensesBeforeSettings);
        await saveSettings(before.name, before.currency, limits.delete_days, weekly.enabled);
        assert.equal((await api("settings")).name, before.name);
        assert.deepEqual(await api("settings/retention"), limits);
        assert.equal((await api("settings")).currency, before.currency);
        assert.equal((await api("review/weekly?limit=1")).enabled, weekly.enabled);
        assert.equal(await stage.text("data/expenses/2026.json"), expensesBeforeSettings);
        record("Saves: Name, main currency, weekly schedule and Delete limit save and restore");
        if (persona === "asha") {
          const clickButton = async (name) => {
            const button = page.getByRole("button", { name, exact: true });
            await expect(button).toBeEnabled();
            await button.click();
          };
          const clickEnabled = async (button) => {
            await expect(button).toBeEnabled();
            await button.click();
          };
          // An earlier case on this server left Queue drafts with the same texts (completed ones last 24 hours).
          await resetDrafts({ empty: true });
          await control("gate", { state: "ready" });
          await go("add/");
          const words = page.locator("#expense-words");
          await words.fill("Fictional pantry 12 cash");
          await clickButton("Continue");
          await expect
            .poll(
              async () =>
                (await api("drafts")).find((item) => item.text === "Fictional pantry 12 cash")
                  ?.state,
            )
            .toBe("question");
          const handed = await control("finish", {});
          await go("queue/?draft=" + handed.id);
          await page.getByRole("button", { name: "Finish it yourself", exact: true }).click();
          const handDate = stage.env.DASHBOARD_TODAY;
          await page
            .getByRole("article", { name: "Finish it yourself", exact: true })
            .getByLabel("Date", { exact: true })
            .fill(handDate);
          await clickButton("Show all postings");
          for (const [index, account, amount] of [
            [1, "Expenses:Groceries", "12.00"],
            [2, "Assets:Cash", "-12.00"],
          ]) {
            const posting = page.getByRole("group", { name: "Posting " + index, exact: true });
            await chooseAccount(posting.getByLabel("Account", { exact: true }), account);
            await posting.getByLabel("Amount", { exact: true }).fill(amount);
          }
          await clickButton("Save and add");
          await expect.poll(async () => (await api("drafts/" + handed.id)).state).toBe("added");
          const handEntry = (await api("drafts/" + handed.id)).result.entry_id;
          await go("queue/?correct=" + handEntry);
          const editor = page.getByRole("article", { name: "Edit entry", exact: true });
          const edited = "Fictional pantry, checked";
          await editor.getByLabel("Description", { exact: true }).fill(edited);
          await clickButton("Save");
          await expect(page.getByText("Correction saved", { exact: true })).toBeVisible();
          await expect
            .poll(async () => (await api("drafts/" + handed.id)).result.description)
            .toBe(edited);
          await page.getByRole("button", { name: "Back to Queue", exact: true }).click();
          // Back loads a page; a navigation started before it finishes can lose to it.
          await page.waitForURL((url) => !url.searchParams.has("correct"));
          await go("queue/?correct=" + handEntry);
          await editor.getByLabel("Description", { exact: true }).fill("Discard these words");
          await editor.getByRole("button", { name: "Cancel", exact: true }).click();
          await page.getByRole("button", { name: "Discard changes", exact: true }).click();
          await expect(editor).toHaveCount(0);
          assert.equal((await api("drafts/" + handed.id)).result.description, edited);
          await control("finish", { clear: true });
          await go("add/");
          await words.fill("Paper Lantern subscription");
          await expect(
            page.getByRole("button", { name: "Add as usual", exact: true }),
          ).toBeVisible();
          await page.getByLabel("Payment date", { exact: true }).fill("2026-11-14");
          await control("receipt-answer", {
            date: "2026-11-14",
            amount: "120.00",
            currency: before.currency,
          });
          const picture = await fetch(base + "__test/receipt", { method: "POST" });
          await page.getByLabel("Upload files", { exact: true }).setInputFiles({
            name: "Fictional-receipt.png",
            mimeType: "image/png",
            buffer: Buffer.from(await picture.arrayBuffer()),
          });
          await expect(page.locator(".pending-upload")).toHaveCount(0);
          const paymentOnly = page.getByRole("radio", { name: "This payment only", exact: true });
          if (await paymentOnly.isVisible()) await paymentOnly.check();
          // The card hides while the receipt is checked, and keeps the date chosen on it.
          await expect(
            page.getByRole("button", { name: "Add as usual", exact: true }),
          ).toBeEnabled();
          await expect(page.getByLabel("Payment date", { exact: true })).toHaveValue("2026-11-14");
          await clickButton("Add as usual");
          let usual;
          await expect
            .poll(
              async () => {
                usual = (await api("drafts?include_added=true")).find(
                  (item) => item.text === "Paper Lantern subscription",
                );
                return usual?.receipt_reading?.state;
              },
              { timeout: 180000 },
            )
            .toBe("question");
          await go("add/?draft=" + usual.id);
          await clickButton("Keep the entry");
          await expect(
            page.getByText("Entry kept. Receipt notes saved.", { exact: true }),
          ).toBeVisible();
          for (const path of usual.result.sources) {
            assert.ok((await readFile(join(stage.ledger, path))).length > 0);
          }
          record(
            "Saves: Add, Hand add, Edit, Usual and receipt choice reach Queue results. Cancel edit leaves the saved entry intact",
          );
          const openDelete = async () => {
            await expect
              .poll(async () => {
                const { ready, commit } = await api("data-status");
                return !!ready && ready === commit;
              })
              .toBe(true);
            await go("explorer/?month=" + handDate.slice(0, 7) + "&entry=" + handEntry);
            await page
              .locator("#transaction-inspector")
              .getByRole("button", { name: "Delete", exact: true })
              .click();
            return page
              .getByRole("dialog", { name: "Move this entry to Trash?", exact: true })
              .getByRole("button", { name: "Move to Trash", exact: true });
          };
          const row = page.locator(".trash-row");
          const rowRestore = row.getByRole("button", { name: "Restore", exact: true });
          const moving = await openDelete();
          await clickEnabled(moving);
          await expect(page.locator(".retention-notice")).toContainText(edited + " moved to Trash");
          await go("trash/");
          await clickEnabled(rowRestore);
          await expect(row).toHaveCount(0);
          await (await openDelete()).click();
          await expect(page.locator(".retention-notice")).toContainText("moved to Trash");
          await go("trash/");
          await row.getByRole("button", { name: "Delete now", exact: true }).click();
          await clickEnabled(
            page
              .getByRole("dialog", { name: "Delete this item for good?", exact: true })
              .getByRole("button", { name: "Delete now", exact: true }),
          );
          await expect(row).toHaveCount(0);
          const created = await fetch(base + "api/drafts", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: "Fictional retention words" }),
          });
          assert.equal(created.status, 201, await created.clone().text());
          const draft = (await created.json()).id;
          await go("queue/?draft=" + draft);
          const detail = page.getByRole("article", { name: "Item details", exact: true });
          await clickEnabled(detail.getByRole("button", { name: "Discard", exact: true }));
          await expect.poll(async () => (await api("drafts/" + draft)).trashed_at).toBeTruthy();
          await go("trash/");
          await clickEnabled(rowRestore);
          await expect(row).toHaveCount(0);
          assert.equal((await api("drafts/" + draft)).state, "editing");
          record("Saves: Delete, Restore, Remove for good and Queue discard and restore");
          await go("forecast/?section=rules");
          await ruleRow(page, "Willow Energy")
            .getByRole("button", { name: "Edit rule", exact: true })
            .click();
          const ruleEdit = page.getByRole("dialog", { name: "Edit rule", exact: true });
          await ruleEdit.getByLabel("Description", { exact: true }).fill("Willow Energy utilities");
          await clickButton("Save rule");
          await expect(ruleEdit).toHaveCount(0);
          const editedRule = async () =>
            (await api("rules")).rules.find(
              (rule) => rule.description === "Willow Energy utilities",
            );
          await expect.poll(async () => !!(await editedRule())).toBe(true);
          await go("add/");
          await words.fill("Willow Energy utilities 650 " + before.currency);
          await page.getByLabel("Bill only. Not paid yet", { exact: true }).check();
          await clickButton("Save bill");
          await expect(page.locator(".just-added-row").first()).toContainText("Bill saved");
          await expect.poll(async () => (await editedRule())?.bill?.amount).toBe("650.00");
          record("Saves: rule edit and bill intake save");
          const cardName = `Fictional-saves-${persona}-${theme}-${width}.pdf`;
          await go("add/");
          await page.getByLabel("Upload files", { exact: true }).setInputFiles({
            name: cardName,
            mimeType: "application/pdf",
            buffer: await readFile(
              new URL(`../../../fixtures/statements/${persona}/card.pdf`, import.meta.url),
            ),
          });
          await expect(page.locator(".pending-upload")).toHaveCount(0);
          await expect(page.locator(".file-interpretation")).toContainText("Statement");
          await clickButton("Continue");
          let card;
          await expect
            .poll(
              async () => {
                card = (await api("statements")).sessions.find(
                  (item) => item.original_name === cardName,
                );
                return card?.state;
              },
              { timeout: 60000 },
            )
            .toBe("found");
          await go("queue/?session=" + card.id);
          await page.getByRole("button", { name: "Review checklist", exact: true }).click();
          for (const item of card.plan.items.filter((each) => each.needs_user))
            await page
              .getByRole("combobox", {
                name: "Decision for " + item.row.description,
                exact: true,
              })
              .selectOption("pending");
          await page.getByRole("button", { name: "Review apply", exact: true }).click();
          await clickButton("Apply statement");
          await expect(
            page.getByRole("heading", { name: "Statement applied", exact: true }),
          ).toBeVisible({ timeout: 120000 });
          const { source } = (await api("statements/" + card.id)).result;
          assert.ok((await readFile(join(stage.ledger, source))).length > 0);
          record("Saves: statement Continue and Apply save");
        }
        await quiesce();
        await control("reset-review", {});
      };
      const runShell = async () => {
        await control("gate", { state: "ready" });
        const seeded = await resetDrafts({ persona, empty: persona === "empty" });
        await go("add/");
        await expect(page.locator("#expense-words")).toBeEnabled();
        await expect(page.locator(".agent-notice")).toHaveCount(0);
        // A single ordered source list, with one divider separating work and views.
        assert.deepEqual(
          await page
            .locator(".sidebar nav a")
            .evaluateAll((nodes) => nodes.map((node) => node.title)),
          labels,
        );
        assert.equal(await page.locator(".sidebar nav hr").count(), 1);
        assert.equal(await page.locator('.sidebar nav a[href*="statements"]').count(), 0);
        await expect(page.locator(".identity:visible")).toContainText(initialManifest.name);
        await expect(settingsButton()).toHaveCount(1);
        const nav = page.locator(width > 760 ? ".sidebar nav" : ".phone-live-nav");
        const draftsLink = nav.locator('a[href$="queue/"]');
        if (seeded.attention)
          await expect(draftsLink.locator(".nav-count")).toHaveText(
            new RegExp(`^(?:, )?${seeded.attention}(?: needs? attention)?$`),
          );
        else await expect(draftsLink.locator(".nav-count")).toHaveCount(0);
        // While the ledger is busy the server repeats its previous answer, marked fresh: false.
        let reviewData;
        await expect
          .poll(async () => {
            reviewData = await (await fetch(base + "api/review")).json();
            return reviewData.fresh;
          })
          .not.toBe(false);
        const reviewLink = nav.locator('a[href$="review/"]');
        if (reviewData.count)
          await expect(reviewLink.locator(".nav-count")).toContainText(String(reviewData.count));
        else await expect(reviewLink.locator(".nav-count")).toHaveCount(0);
        await expect(reviewLink.locator(".important")).toHaveCount(reviewData.important ? 1 : 0);
        if (width > 760) {
          await page.locator(".skip-link").focus();
          await page.keyboard.press(shellTab);
          await expect(page.locator(".sidebar .wordmark")).toBeFocused();
          for (const name of labels) {
            await page.keyboard.press(shellTab);
            await expect(
              page.locator(".sidebar nav a").filter({
                has: page.locator(".sidebar-label", { hasText: new RegExp("^" + name + "$") }),
              }),
            ).toBeFocused();
          }
          const actions = page.locator(".sidebar-footer .sidebar-button");
          for (const action of await actions.all()) {
            await page.keyboard.press(shellTab);
            await expect(action).toBeFocused();
          }
          await expect(settingsButton()).toBeFocused();
          await page.locator(":focus").evaluate((element) => element.blur());
        }
        if (width < 760) {
          assert.deepEqual(
            await page
              .locator(".phone-live-nav > a,.phone-live-nav > button")
              .evaluateAll((nodes) =>
                nodes.map((node) => node.textContent.replace(/\d+/g, "").trim()),
              ),
            ["Add", "Queue", "Review", "Views"],
          );
          await page.getByRole("button", { name: "Views", exact: true }).click();
          assert.deepEqual(
            await page.locator("#phone-more-views nav a").allTextContents(),
            labels.slice(3),
          );
          await expect(page.locator("#phone-more-views nav a").first()).toBeFocused();
          for (let i = 1; i < 5; i++) {
            await page.keyboard.press(shellTab);
            await expect(page.locator("#phone-more-views nav a").nth(i)).toBeFocused();
          }
          const appearanceRow = page.locator("#phone-more-views .appearance");
          await page.keyboard.press(shellTab);
          await expect(appearanceRow).toBeFocused();
          await expect(appearanceRow).toHaveText(
            (theme === "light" ? "Dark" : "Light") + " appearance",
          );
          await expect(appearanceRow.locator(".icon")).toHaveCount(1);
          assert.equal(
            await appearanceRow.evaluate((node) => getComputedStyle(node).borderTopWidth),
            "0px",
          );
          await page.keyboard.press("Enter");
          await expect(page.locator("html")).toHaveAttribute(
            "data-theme",
            theme === "light" ? "dark" : "light",
          );
          await page.keyboard.press("Space");
          await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
          await page.keyboard.press("Escape");
          await expect(page.getByRole("button", { name: "Views", exact: true })).toBeFocused();
          await page.getByRole("button", { name: "Views", exact: true }).click();
        }
        if (width < 760) {
          for (const badge of await page.locator(".phone-live-nav .nav-count").all()) {
            const { position, ratio } = await measureContrast(badge);
            assert.equal(position, "static");
            assert.ok(ratio >= 4.5, `Phone badge contrast ${ratio.toFixed(2)}`);
          }
          for (const link of await page.locator("#phone-more-views nav a").all()) {
            assert.equal(
              await link.evaluate((node) => getComputedStyle(node).color),
              await page.locator("body").evaluate((node) => getComputedStyle(node).color),
            );
          }
        }
        if (width > 760) {
          // Footer: Trash, appearance, Help and Settings share one column of ordinary rows,
          // no visible status line, and a build time that never breaks inside.
          const footer = await page.locator(".sidebar-footer").evaluate((node) => {
            const rows = [...node.children].filter(
              (child) => getComputedStyle(child).display !== "none",
            );
            const box = (element) => element.getBoundingClientRect();
            const time = node.querySelector(".data-built-time");
            return {
              classes: rows.map((row) => row.className),
              icons: [...node.querySelectorAll(".sidebar-button > .icon")].map((icon) =>
                Math.round(box(icon).left),
              ),
              labels: [...node.querySelectorAll(".sidebar-button .sidebar-label")].map((label) =>
                Math.round(box(label).left),
              ),
              gaps: rows.slice(1).map((row, i) => Math.round(box(row).top - box(rows[i]).bottom)),
              colors: [...node.querySelectorAll(".sidebar-button")].map(
                (button) => getComputedStyle(button).color,
              ),
              settings: node.querySelectorAll('[title="Settings"]').length,
              timeWrap: getComputedStyle(time).whiteSpace,
              timeLines: time.getClientRects().length,
            };
          });
          assert.deepEqual(
            footer.classes,
            ["sidebar-button", "sidebar-button", "sidebar-button", "sidebar-button", "data-built"],
            "Settings sits below the other footer actions",
          );
          assert.equal(
            new Set(footer.icons).size,
            1,
            `Footer icons share one column: ${footer.icons}`,
          );
          assert.equal(
            new Set(footer.labels).size,
            1,
            `Footer labels share one column: ${footer.labels}`,
          );
          assert.equal(
            new Set(footer.gaps).size,
            1,
            `Footer rows are evenly spaced: ${footer.gaps}`,
          );
          assert.equal(new Set(footer.colors).size, 1, "Trash is not accent-coloured");
          const navIcon = await page
            .locator(".sidebar nav a .icon")
            .first()
            .evaluate((icon) => Math.round(icon.getBoundingClientRect().left));
          assert.ok(
            Math.abs(navIcon - footer.icons[0]) <= 1,
            `Footer icons align with the view icons (${navIcon} vs ${footer.icons[0]})`,
          );
          assert.equal(footer.settings, 1, "Settings has one gear in the footer");
          assert.equal(footer.timeWrap, "nowrap");
          assert.equal(footer.timeLines, 1, "The build time stays on one line");
        } else {
          // Phone Views sheet (still open): view links, then quiet rows (appearance, Trash, Help), then Settings and Close views.
          await expect(page.locator("#phone-more-views")).toBeVisible();
          assert.deepEqual(
            await page
              .locator("#phone-more-views .phone-more-rows > *")
              .evaluateAll((nodes) =>
                nodes.map((node) => node.textContent.replace(/[,\d]|items?$/g, "").trim()),
              ),
            [(theme === "light" ? "Dark" : "Light") + " appearance", "Trash", "Help & Shortcuts"],
          );
          assert.deepEqual(await page.locator("#phone-more-views > .button").allTextContents(), [
            "Settings",
            "Close views",
          ]);
          for (const row of await page.locator("#phone-more-views .phone-more-rows > *").all())
            assert.equal(
              await row.evaluate((node) => getComputedStyle(node).borderTopWidth),
              "0px",
              "Sheet rows are text rows, not outlined buttons",
            );
        }
        await overflow("navigation");
        await snap("nav-" + persona);
        record("navigation order, actionable badges and plain Review count");
        if (width < 760) await page.keyboard.press("Escape");
        await page.keyboard.press("Tab");
        await openSettings();
        await expect(page.getByLabel("Main currency", { exact: true })).toBeEnabled();
        await expect(page.locator(".settings-editor h1")).toHaveText("Ledger & display");
        await expect(page.locator(".settings-content")).toBeVisible();
        await expect(page.locator(".settings-return")).toBeVisible();
        const opposite = theme === "light" ? "dark" : "light";
        await page
          .getByRole("dialog")
          .getByRole("button", {
            name: (opposite === "light" ? "Light" : "Dark") + " appearance",
            exact: true,
          })
          .click();
        await expect(page.locator("html")).toHaveAttribute("data-theme", opposite);
        await page
          .getByRole("dialog")
          .getByRole("button", {
            name: (theme === "light" ? "Light" : "Dark") + " appearance",
            exact: true,
          })
          .click();
        await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
        await expect(page.getByRole("dialog")).toContainText(
          "New accounts start in this currency. Changing it doesn’t change existing accounts.",
        );
        if (persona === "sam")
          await expect(page.locator("[data-existing-currencies]")).toHaveText(
            "Bramble Current and Bramble Card kept GBP.",
          );
        await overflow("Settings");
        await snap("settings-" + persona);
        // Tab order and focus containment use the real dialog, including reverse wrap.
        await page.getByLabel("Name", { exact: true }).focus();
        await page.keyboard.press("Tab");
        await expect(page.getByLabel("Main currency", { exact: true })).toBeFocused();
        await page.keyboard.press("Shift+Tab");
        await expect(page.getByLabel("Name", { exact: true })).toBeFocused();
        for (let i = 0; i < 12; i++) {
          await page.keyboard.press("Tab");
          assert.ok(
            await page
              .getByRole("dialog")
              .evaluate((dialog) => dialog.contains(document.activeElement)),
          );
        }
        await closeDialog();
        await expect(settingsButton()).toBeFocused();
        for (const narrow of [320, width]) {
          await page.setViewportSize({ width: narrow, height });
          await openSettings();
          await overflow("Settings at " + narrow);
          if (narrow === 320) await snap("settings-320");
          await closeDialog();
        }
        record("Settings controls, keyboard order, focus return and 320px fit");
        await profiled(runUpdateNotice)(tools, timed);
        await profiled(runAgentSignIn)(tools, timed);
        await chartSizing(tools);
        // All routes render with no console/page errors, no document overflow, both themes and widths.
        for (const route of routes) {
          await go(route + "/");
          await overflow(route);
          await page.setViewportSize({ width: 320, height });
          await overflow(route + " at 320");
          await page.setViewportSize(size);
          if (persona === "empty" && ["explorer", "atlas", "journal", "forecast"].includes(route)) {
            await expect(page.locator(".viewing-empty")).toBeVisible();
            await expect(page.locator('.content svg[role="img"]')).toHaveCount(0);
            await snap(route + "-empty");
          }
          if (persona === "empty" && ["review", "account-summary"].includes(route))
            await snap(route === "review" ? "review-empty" : "accounts-no-balances");
          if (persona === "empty" && route === "atlas") {
            const icons = await page.evaluate(() => [
              document.querySelector(".viewing-empty > .icon")?.innerHTML,
              document.querySelector('a[href$="atlas/"] .icon')?.innerHTML,
              document.querySelector('a[href$="explorer/"] .icon')?.innerHTML,
            ]);
            assert.ok(icons[1], "The Atlas navigation icon is present");
            assert.equal(icons[0], icons[1], "Atlas’s empty state uses the Atlas icon");
            assert.notEqual(icons[0], icons[2]);
          }
          if (persona === "empty" && route === "account-summary") {
            // an empty ledger's Accounts offers opening balances, opening the first run's accounts step.
            const setup = page
              .locator(".opening-invitation")
              .getByRole("link", { name: "Set up opening balances", exact: true });
            await expect(setup).toBeVisible();
            await expect(
              page
                .locator(".opening-invitation")
                .getByRole("link", { name: "Add your first expense", exact: true }),
            ).toBeVisible();
            await setup.click();
            await expect(
              page.getByRole("heading", { name: "Your accounts, as of today", exact: true }),
            ).toBeVisible();
            assert.ok(page.url().includes("setup=today"), "The setup step is in the address");
            const declared = Object.values(JSON.parse(initialAccounts).accounts).filter(
              (meta) => meta.kind && meta.currency,
            ).length;
            await expect(page.locator(".setup-account")).toHaveCount(declared);
            await expect(page.locator(".setup-account .account-name").first()).toHaveAttribute(
              "readonly",
              "",
            );
            await page.locator(".setup-account .account-balance").first().fill("75");
            await page.locator(".setup-account .account-balance").first().blur();
            await expect(page.locator(".setup-account .account-balance").first()).toHaveValue(
              "75.00",
            );
            await overflow("opening balances from Accounts");
            await snap("accounts-opening-setup");
            await page.goBack();
            await expect(
              page.getByRole("heading", { name: "Accounts", exact: true }),
            ).toBeVisible();
            await expect(setup).toBeVisible();
            record("empty Accounts routes to opening balances and back without a commit");
          }
          await emptyTargets();
        }
        record(
          "all nine routes render at 320px and target viewport without overflow or console errors",
        );
        // November is empty in every source persona, even though data ends in October.
        const stale = JSON.parse(
          await readFile(join(stage.dash, "app/data/dashboard.json"), "utf8"),
        );
        const currentMonth = stage.env.DASHBOARD_TODAY.slice(0, 7);
        stale.meta.defaultMonth = "2026-10";
        stale.meta.today = "2026-10-31";
        stale.months = stale.months.filter((row) => row.month !== currentMonth);
        const oldData = (route) =>
          route.fulfill({
            status: 200,
            contentType: "application/gzip",
            body: gzipSync(JSON.stringify(stale)),
          });
        await page.route("**/dashboard.json.gz", oldData);
        await go("explorer/");
        await expect(
          page.getByText("Nothing recorded this month yet", { exact: true }),
        ).toBeVisible();
        await expect(page.locator(".metrics,.calendar,.currency-series")).toHaveCount(0);
        await snap("explorer-current-empty");
        await page.unroute("**/dashboard.json.gz", oldData);
        await page.getByRole("button", { name: "Previous month", exact: true }).click();
        await expect(page).toHaveURL(/month=2026-10/);
        if (persona !== "empty")
          await expect(page.locator(".entries-table tbody tr").first()).toBeVisible();
        await page.getByRole("button", { name: "Next month", exact: true }).click();
        await expect(
          page.getByText("Nothing recorded this month yet", { exact: true }),
        ).toBeVisible();
        await go("forecast/");
        if (persona !== "empty") {
          for (const list of await page.locator(".forecast-items").all()) {
            await expect(list.locator(".estimate")).toHaveCount(1);
            await expect(list.locator("li").last()).toHaveClass("estimate");
            await expect(list.locator(".estimate .row-sub")).toContainText("The whole month");
            await expect(list.locator(".estimate .row-sub")).toContainText("a month");
            await expect(list.locator(".estimate .row-sub")).toHaveCSS("white-space", "normal");
          }
          await snap("forecast-variable-whole-month");
        }
        record(
          "empty current month opens by default, previous month is one step back, Forecast has one final variable row per currency",
        );
        // Real gate checks run against the fake CLI; GET status never triggers them.
        for (const state of ["signed out", "paused", "missing", "unavailable"]) {
          const status = await control("gate", { state });
          const shown = state === "missing" ? "paused" : state;
          assert.equal(status.state, shown);
          await go("add/");
          await refresh();
          if (state === "unavailable") await expect(page.locator(".agent-notice")).toHaveCount(0);
          else {
            await expect(page.locator(".agent-notice")).toHaveAttribute("data-agent-state", shown);
            await expect(page.locator(".agent-notice")).toHaveCount(1);
          }
          await page.locator("#expense-words").fill("Paper Kite Market, 12, paid with cash");
          const save = page.getByRole("button", { name: "Continue", exact: true });
          if (state === "unavailable") await expect(save).toBeEnabled();
          else await expect(save).toBeDisabled();
          await expect(page.locator("#expense-words")).toBeEnabled();
          await expect(page.getByRole("button", { name: "Upload", exact: true })).toBeEnabled();
          if (state === "signed out") {
            await expect(
              page.locator(".agent-notice").getByRole("button", { name: "Sign in to Codex" }),
            ).toBeVisible();
            await expect(page.locator(".agent-notice strong")).toHaveText(
              "The agent isn’t signed in.",
            );
          }
          if (state === "missing") {
            await expect(page.locator(".agent-notice strong")).toHaveText("Codex can’t run.");
            await expect(page.locator(".agent-notice")).toContainText("Install it (");
          }
          if (state === "paused") {
            await expect(page.locator(".agent-notice")).toContainText(
              /Codex 9\.9\.\d+ did not pass the isolation check/,
            );
            await expect(page.locator(".agent-notice")).toContainText(
              "Statements read by the built-in reader still work",
            );
            await expect(page.locator(".agent-notice strong")).toHaveText("Add is paused.");
            // The gate's diagnostic stays behind Check details.
            await expect(page.locator(".agent-notice details summary")).toHaveText("Check details");
            await expect(page.locator(".agent-notice details")).not.toHaveAttribute("open", "");
            await expect(page.locator(".agent-notice details > p")).toBeHidden();
          }
          // The save bar never says it is ready while the agent keeps Continue disabled.
          if (state !== "unavailable") {
            await expect(page.locator(".add-savebar strong")).toHaveText(
              shown === "paused" ? "Add is paused" : "Sign in to continue",
            );
          }
          const addTitle =
            state === "unavailable"
              ? null
              : await page.locator(".agent-notice strong").textContent();
          await overflow("notice " + state);
          if (persona !== "empty")
            await snap("notice-add-" + persona + "-" + state.replace(" ", "-"));
          await openPanel(page, "agents");
          await expect(page.locator(".settings-body .agent-notice")).toHaveAttribute(
            "data-agent-state",
            shown,
          );
          if (state === "paused")
            await expect(page.locator(".model-card").first()).toContainText(
              /Codex 9\.9\.\d+ · untested version/,
            );
          await overflow("Settings " + state);
          if (addTitle)
            await expect(page.locator(".settings-body .agent-notice strong")).toHaveText(addTitle);
          await expect(page.locator(".model-card").first().locator(".agent-notice")).toBeVisible();
          await expect(page.locator(".model-card")).toHaveCount(2);
          if (persona === "jordan") await snap("settings-" + state.replace(" ", "-"));
          await closeDialog();
          await go("queue/" + (seeded.ids.length ? "?draft=" + seeded.ids[0] : ""));
          await refresh();
          await expect(page.locator(".agent-notice")).toHaveCount(1);
          if (addTitle) await expect(page.locator(".agent-notice strong")).toHaveText(addTitle);
          if (seeded.ids.length) {
            const answer = page.locator(".draft-question select");
            await answer.selectOption({ index: 1 });
            await expect(answer).toBeEnabled();
            const send = page.getByRole("button", { name: "Send answer", exact: true });
            if (state === "unavailable") await expect(send).toBeEnabled();
            else await expect(send).toBeDisabled();
          }
          if (persona === "jordan") await snap("notice-drafts-" + state.replace(" ", "-"));
          if (persona === "asha" || persona === "jordan") {
            const failed = seeded.ids[persona === "asha" ? 1 : 2];
            await go("queue/?draft=" + failed);
            await refresh();
            const retry = page.getByRole("button", { name: "Retry", exact: true });
            if (state === "unavailable") await expect(retry).toBeEnabled();
            else await expect(retry).toBeDisabled();
          }
          await go("statements/");
          await expect(page).toHaveURL(base + "add/");
          await expect(page.getByLabel("Upload files", { exact: true })).toBeEnabled();
        }
        record(
          "fake-driven signed out, paused, missing program and unavailable notices and submission/retry/answer gating; statement selection remains usable",
        );
        if (theme === "light" && width === 1440) {
          await control("gate", { state: "ready", check: false });
          await go("add/");
          await refresh();
          await expect(page.locator(".agent-notice")).toHaveCount(0);
          await page.locator("#expense-words").fill("Paper Kite Market, 12, paid with cash");
          await page.getByRole("button", { name: "Continue", exact: true }).click();
          await expect
            .poll(
              async () => {
                const rows = await (await fetch(base + "api/drafts")).json();
                return rows.some(
                  (row) =>
                    row.text === "Paper Kite Market, 12, paid with cash" &&
                    row.state === "question",
                );
              },
              { timeout: 20000 },
            )
            .toBe(true);
          assert.equal((await (await fetch(base + "api/agent-status")).json()).state, "ready");
          assert.ok(
            (await readFile(join(stage.root, "fake.calls"), "utf8")).includes("stdin_closed"),
          );
          record(
            "an unavailable check retries on the next real draft through the offline fake agent",
          );
        }
        await control("gate", { state: "ready" });
        await resetDrafts({ persona, empty: true });
        // One shared word only suggests a persona's usual payment, with no primary button; choosing it opens the
        // card, whose Add as usual is then the page's one primary action.
        const weak = {
          asha: ["Paper Kite Market, 12, paid with cash", "Paper Lantern subscription"],
          jordan: ["Birch rent 100 USD", "October rent"],
        }[persona];
        if (weak) {
          await go("add/");
          await refresh();
          const words = page.locator("#expense-words"),
            guess = page.getByRole("complementary", { name: "Usual payment" }),
            save = page.locator(".add-savebar .button"),
            barTitle = page.locator(".add-savebar strong");
          const idle = (await words.boundingBox()).height;
          await words.fill(weak[0]);
          await expect(guess).toContainText("Is this your " + weak[1] + "?");
          await expect(save).toBeEnabled();
          await expect(guess.locator(".primary")).toHaveCount(0);
          await expect(page.getByRole("button", { name: "Add as usual", exact: true })).toHaveCount(
            0,
          );
          await expect(save).toHaveText("Continue");
          await expect(save).toHaveClass(/\bprimary\b/);
          await expect(barTitle).toHaveText("Ready to continue");
          await page.mouse.move(1, 1);
          await snap("usual-suggestion");
          await guess.getByRole("button", { name: "Show usual payment", exact: true }).click();
          await expect(guess.getByRole("heading", { name: weak[1], exact: true })).toBeVisible();
          await guess.getByRole("radio", { name: "This payment only", exact: true }).check();
          await expect(
            page.getByRole("button", { name: "Add as usual", exact: true }),
          ).toBeEnabled();
          await expect(save).toBeEnabled();
          await expect(save).toHaveText("Add as usual");
          await expect(barTitle).toHaveText(weak[1]);
          await expect(
            guess.getByRole("button", { name: "Send to the agent instead", exact: true }),
          ).not.toHaveClass(/\bprimary\b/);
          assert.deepEqual(
            await page
              .locator(".add-page .button.primary")
              .filter({ visible: true })
              .allInnerTexts(),
            ["Add as usual"],
            "Add as usual is the only primary button beside the card",
          );
          await expect(page.locator(".expense-interpretation")).toHaveCount(0);
          if (width > 1000)
            assert.ok(
              (await words.boundingBox()).height <= idle + 1,
              "The card does not stretch the words box",
            );
          const sizes = await guess.evaluate((node) =>
            [...node.querySelectorAll(".rule-match-reason,.live-hint")].map(
              (n) => getComputedStyle(n).fontSize,
            ),
          );
          assert.equal(
            new Set(sizes).size,
            1,
            "Card hints share one type size: " + sizes.join(", "),
          );
          await page.mouse.move(1, 1);
          await snap("usual-chosen");
          await words.fill("");
          await expect(guess).toHaveCount(0);
          await expect(save).toHaveText("Continue");
          record(
            "one shared word suggests a usual payment quietly; the chosen card keeps Add as usual as the one primary action",
          );
          await resetDrafts({ persona, empty: true }); // Typing autosaved an editing draft; the empty Queue checks follow.
        }
        await go("queue/");
        await refresh();
        await expect(page.locator(".agent-notice")).toHaveCount(0);
        await expect(page.getByText("No items waiting.", { exact: true })).toBeVisible();
        await expect(page.locator(".drafts-page .viewing-empty > .icon")).toHaveCount(1);
        await expect(
          page
            .locator(".drafts-page .viewing-empty")
            .getByRole("link", { name: "Add an expense", exact: true }),
        ).toBeVisible();
        await expect(page.locator(".drafts-page .page-heading p")).not.toContainText("0 need");
        await expect(
          page.locator(
            '.sidebar a[href$="queue/"] .nav-count,.phone-live-nav a[href$="queue/"] .nav-count',
          ),
        ).toHaveCount(0);
        if (persona === "empty") await snap("drafts-empty");
        record("ready has no banner, and no pending work has no Drafts badge");
        // Existing and opening-only account currency dialogs use the real endpoints.
        const metadata = JSON.parse(initialAccounts).accounts;
        const fixed =
          persona === "asha"
            ? "Assets:Bank:Saffron Reserve"
            : persona === "sam"
              ? "Assets:Bank:Bramble Current"
              : persona === "jordan"
                ? "Assets:Bank:Alder Checking"
                : null;
        if (fixed) {
          await go("account-summary/?account=" + encodeURIComponent(fixed));
          await page.getByRole("button", { name: "Account details", exact: true }).click();
          await expect(page.locator("[data-fixed-currency]")).toHaveText(metadata[fixed].currency);
          await expect(page.getByRole("dialog").getByRole("combobox")).toHaveCount(0);
          await expect(page.getByRole("dialog")).toContainText("so its currency is fixed.");
          // Name, Kind and Currency are spaced evenly.
          const gaps = await page.getByRole("dialog").evaluate((dialog) => {
            const terms = [...dialog.querySelectorAll(".account-details-facts dt")],
              values = [...dialog.querySelectorAll(".account-details-facts dd")];
            return terms
              .slice(1)
              .map(
                (term, i) =>
                  term.getBoundingClientRect().top - values[i].getBoundingClientRect().bottom,
              );
          });
          assert.equal(gaps.length, 2);
          assert.ok(Math.abs(gaps[0] - gaps[1]) <= 2, `Account facts share one rhythm (${gaps})`);
          assert.doesNotMatch(
            await page.getByRole("dialog").innerText(),
            /transaction [0-9a-f]{16}|Assets:|Liabilities:/,
          );
          assert.equal(
            await page
              .locator(".dialog-close")
              .evaluate((node) => getComputedStyle(node, "::after").opacity),
            "0",
          );
          await overflow("fixed currency dialog");
          if (persona === "sam") await snap("account-fixed");
          await page.setViewportSize({ width: 320, height });
          await overflow("fixed currency at 320");
          await page.setViewportSize(size);
          await closeDialog();
        }
        if (persona === "jordan")
          await timed("account-currency", async () => {
            await go(
              "account-summary/?account=" +
                encodeURIComponent("Assets:Bank:Meadow Savings") +
                "|USD",
            );
            await page.getByRole("button", { name: "Account details", exact: true }).click();
            await expect(page.getByLabel("Currency", { exact: true })).toHaveValue("USD");
            await page.getByLabel("Currency", { exact: true }).selectOption("EUR");
            const opening = JSON.parse(originalExpenses)
              .flatMap((row) => row.postings)
              .filter((post) => post.account === "Assets:Bank:Meadow Savings")
              .reduce((sum, post) => sum + Number(post.amount), 0);
            await expect(page.getByRole("dialog")).toContainText(
              "Opening balance: " + money(opening, "EUR"),
            );
            await overflow("changeable account dialog");
            await snap("account-changeable");
            await page.setViewportSize({ width: 320, height });
            await overflow("changeable currency at 320");
            await page.setViewportSize(size);
            if (theme === "light" && width === 1440) {
              await page.getByRole("button", { name: "Save account", exact: true }).click();
              await expect(page.getByRole("dialog")).toHaveCount(0, { timeout: 120000 });
              const saved = await stage.json("data/accounts.json");
              assert.equal(saved.accounts["Assets:Bank:Meadow Savings"].currency, "EUR");
              const body = { account: "Assets:Bank:Meadow Savings", currency: "USD" };
              const response = await fetch(base + "api/accounts/currency", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body),
              });
              assert.ok(response.ok, await response.text());
              await page.reload();
            } else await closeDialog();
          });

        record(
          "fixed currency is plain text with cause; opening-only currency relabels and commits without conversion",
        );
        if (persona === "sam") {
          for (const [month, values] of [
            ["06", { GBP: 1846.2 }],
            ["07", { GBP: 892.4, EUR: 1268.6 }],
            ["08", { EUR: 2034.8 }],
          ]) {
            await go("explorer/?month=2026-" + month);
            for (const [currency, value] of Object.entries(values))
              await expect(page.locator(".metrics .metric").first()).toContainText(
                money(value, currency),
              );
            assert.equal(await page.locator('.trend-currency[data-currency="GBP"] svg').count(), 1);
            assert.equal(await page.locator('.trend-currency[data-currency="EUR"] svg').count(), 1);
            assert.equal(await page.locator(".trend-currency").count(), 2);
            assert.equal(await page.locator(".trend-currency svg").count(), 2);
            assert.equal(
              await page.locator(".explorer-aside .calendar").count(),
              Object.keys(values).length,
            );
            await expect(page.locator(".entries-table")).not.toContainText("Opening balance");
            if (month === "07") {
              await expect(
                page.locator(".mixed-category").filter({ hasText: "Food" }),
              ).toContainText("GBP");
              await expect(
                page.locator(".mixed-category").filter({ hasText: "Food" }),
              ).toContainText("EUR");
              const built = JSON.parse(
                await readFile(join(stage.dash, "app/data/dashboard.json"), "utf8"),
              );
              for (const currency of ["GBP", "EUR"]) {
                const row = built.months.find(
                  (row) => row.month === "2026-" + month && row.currency === currency,
                );
                const bars = page.locator(
                  `.category-currency[data-currency="${currency}"] .bar-previous`,
                );
                await expect(bars).toHaveCount(row.comparison ? row.categories.length : 0);
                if (!row.comparison)
                  await expect(
                    page.locator(`.category-currency[data-currency="${currency}"] .delta`),
                  ).toHaveCount(0);
              }
              await expect(
                page.locator(".aside-section-head").filter({ hasText: "Categories" }),
              ).toContainText("whole month");
              const colours = await page
                .locator(".trend-currency .trend-line")
                .evaluateAll((nodes) => nodes.map((node) => getComputedStyle(node).stroke));
              assert.equal(new Set(colours).size, 2);
              for (const currency of ["GBP", "EUR"])
                assert.equal(
                  await page
                    .locator(`.category-currency[data-currency="${currency}"] i`)
                    .first()
                    .evaluate((node) => getComputedStyle(node).backgroundColor),
                  await page
                    .locator(`.trend-currency[data-currency="${currency}"] .trend-line`)
                    .first()
                    .evaluate((node) => getComputedStyle(node).stroke),
                );
            } else await expect(page.locator(".mixed-categories")).toHaveCount(0);
            if (width < 760) {
              assert.ok(
                (await page.locator(".entries-panel").boundingBox()).width > width * 0.85,
                "Explorer entries use the full phone content width",
              );
              const checkRows = async () => {
                const rows = await page
                  .locator(".entries-table tr.interactive")
                  .evaluateAll((nodes) =>
                    nodes.map((node) => {
                      const date = node.querySelector("td.date"),
                        description = node.querySelector(".col-description"),
                        amount = node.querySelector("td.num"),
                        payment = node.querySelector("td.col-payment");
                      const boxes = [date, description, amount].map((cell) => {
                        const b = cell.getBoundingClientRect();
                        return { left: b.left, right: b.right, top: b.top, bottom: b.bottom };
                      });
                      return {
                        boxes,
                        paymentVisible: payment.getClientRects().length > 0,
                        metadata: node.querySelectorAll(".phone-entry-meta").length,
                      };
                    }),
                  );
                assert.ok(rows.length > 0);
                for (const row of rows) {
                  assert.equal(
                    row.paymentVisible,
                    false,
                    "Payment account appears only in merchant metadata on phones",
                  );
                  assert.equal(row.metadata, 1);
                  const [date, description, amount] = row.boxes;
                  assert.ok(
                    date.right <= description.left + 1 && description.right <= amount.left + 1,
                    "Date, description and amount sit beside each other",
                  );
                  assert.ok(
                    date.top < description.bottom && amount.top < description.bottom,
                    "Date and amount share the description row",
                  );
                }
              };
              await checkRows();
              await page.setViewportSize({ width: 320, height });
              await checkRows();
              await overflow("Sam phone rows at 320");
              await page.setViewportSize(size);
            }
            await overflow("Sam " + month);
            await snap("explorer-" + { "06": "june", "07": "july", "08": "august" }[month]);
          }
          // the two-currency page is the one Accounts page: per-currency summaries by group, each account listed once, the day stepper.
          await go("account-summary/");
          const summary = page.locator(".currency-summary");
          await expect(summary).toContainText("GBP accounts");
          await expect(summary).toContainText("EUR accounts");
          await expect(summary).toContainText("£3,284.65");
          await expect(summary).toContainText("€6,558.80");
          await expect(summary).toContainText("€286.40 owed");
          await expect(page.locator(".currency-account-row")).toHaveCount(0);
          await expect(summary.locator(".account-row")).toHaveCount(0);
          for (const name of ["Birken Current", "Bramble Current", "Birken Card", "Bramble Card"])
            await expect(
              page.locator(".account-list .account-row-name", {
                hasText: new RegExp("^" + name + "$"),
              }),
            ).toHaveCount(1);
          await expect(page.locator('.month-stepper[aria-labelledby="as-of-label"]')).toBeVisible();
          await expect(
            page.locator('.page-header input[type="date"]:not(.date-input)'),
          ).toHaveCount(0);
          for (const row of await summary.locator(".currency-group-row").all())
            assert.ok(
              Math.abs((await row.boundingBox()).height - (width < 760 ? 44 : 36)) <= 1,
              "Currency summary rows are one line",
            );
          for (const narrow of [320, width]) {
            await page.setViewportSize({ width: narrow, height });
            await overflow("two-currency Accounts at " + narrow);
          }
          await page.setViewportSize(size);
          await page.mouse.move(1, 1);
          await snap("accounts-populated");
          await summary.getByRole("button", { name: "Credit cards" }).first().click();
          await expect(page.locator(".group-view")).toBeVisible();
          assert.ok(
            page.url().includes("account=Credit+cards") ||
              page.url().includes("account=Credit%20cards"),
            "A currency summary row opens its group",
          );
          await page.goBack();
          await expect(summary).toBeVisible();
          record(
            "Sam June/July/August native amounts, separate chart axes and native net worth minus debt",
          );
        }
        if (persona === "empty") {
          await timed("opening-balances", async () => {
            await control("openings", { enabled: true });
            await go("account-summary/");
            await expect(
              page.getByText("Only opening balances so far.", { exact: true }),
            ).toBeVisible();
            await expect(page.locator(".single-currency")).toContainText("$6,152.75");
            await expect(page.locator(".single-currency > .panel")).toHaveCount(1);
            await expect(page.locator(".net-worth")).toHaveCount(0);
            await expect(page.locator(".single-currency h2")).toHaveText("Net balance");
            await expect(page.locator(".single-currency")).not.toContainText("USD accounts");
            await expect(page.locator(".single-currency small").last()).toHaveText(
              "Card · owed, including unbilled charges",
            );
            await expect(page.locator(".currency-groups")).toContainText("$337.50 owed");
            await expect(page.locator('.content svg[role="img"]')).toHaveCount(0);
            if (width < 760)
              assert.ok(
                (await page.locator(".opening-invitation .button.primary").boundingBox()).height >=
                  44,
                "Opening-account invitation has a 44px phone touch target",
              );
            await snap("accounts-empty");
            await page.getByRole("button", { name: "Meadow Savings", exact: true }).click();
            await expect(page.getByLabel("Currency", { exact: true })).toHaveValue("USD");
            await page.getByLabel("Currency", { exact: true }).selectOption("EUR");
            await expect(page.getByRole("dialog")).toContainText("€4,650.00");
            await snap("account-opening-changeable");
            await closeDialog();
            await go("explorer/");
            await expect(
              page.getByText("Your spending starts here.", { exact: false }),
            ).toBeVisible();
            await expect(page.locator('.content svg[role="img"]')).toHaveCount(0);
            for (const view of ["atlas", "forecast"]) {
              await go(view + "/");
              await expect(
                page.getByText(
                  view === "atlas" ? "Nothing recorded this month yet" : "No expenses yet.",
                  { exact: true },
                ),
              ).toBeVisible();
              await expect(page.locator('.content svg[role="img"]')).toHaveCount(0);
            }
            // Empty Forecast keeps Overview and Rules in the same bar as populated Forecast.
            await expect(
              page.locator(".forecast-sections + .forecast-heading .page-header"),
            ).toBeVisible();
            await expect(page.locator(".viewing-empty > .icon")).toHaveCount(1);
            await quiesce();
            await control("openings", { enabled: false });
          });
          record(
            "opening-only Accounts subtracts debt with no invented history; Explorer invites the first expense",
          );
        }
        if (persona === "asha") {
          await go("account-summary/?account=Investments");
          await expect(page.locator(".holdings-table")).toBeVisible();
          await expect(page.locator(".fund-stats").first()).toContainText("Unrealised gain");
          await expect(page.getByRole("region", { name: "Investment holdings" })).toBeVisible();
          await expect(page.locator(".holdings-table tbody")).toContainText("5.000");
          await snap("investments-portfolio");
          await expect(page.locator(".value-chart").first()).toBeVisible();
          // Accessible chart keyboard inspection and real holdings drill-down.
          const plot = page.getByRole("slider", { name: "Mutual fund values by NAV date" }).first();
          await plot.focus();
          await page.keyboard.press("End");
          await expect(plot).toHaveAttribute(
            "aria-valuenow",
            await plot.getAttribute("aria-valuemax"),
          );
          await expect(page.locator(".chart-tooltip").first()).toBeVisible();
          await page.keyboard.press("Home");
          await expect(plot).toHaveAttribute("aria-valuenow", "1");
          await page.keyboard.press("ArrowRight");
          await page.keyboard.press("Escape");
          await expect(plot).toBeFocused();
          await expect(page.locator(".chart-tooltip")).toHaveCount(0);
          await page
            .locator(".holdings-table a.row-open")
            .filter({ hasText: "Demo Index" })
            .click();
          await expect(page.locator(".accounts")).toHaveAttribute("data-portfolio", "false");
          await expect(page.locator(".fund-stats")).toContainText("Units");
          await snap("investment-activity");

          await page.goBack();
          await expect(page.locator(".holdings-table")).toBeVisible();
          await overflow("Asha investments");
          record(
            "Asha holdings, cost/value/gain, chart keyboard inspection, account drill-down and history return",
          );
        }
      };
      try {
        if ((!focus || focus === "shell") && engine === "chromium" && width <= 760) {
          await go("add/");
          await page.emulateMedia({ forcedColors: "active" });
          try {
            const active = page.locator(".phone-live-nav [aria-current=page]");
            await expect(active).toHaveCSS("border-top-style", "solid");
            await expect(active).toHaveCSS("border-top-width", "3px");
          } finally {
            await page.emulateMedia({ forcedColors: "none" });
          }
        }
        if (!focus && theme === "light" && width === 1440)
          await profiled(runOwnerSettings)(tools, timed);
        if (selection.storeSaves) await runStoreSaves();
        if (selection.shell) await runShell();
        for (const run of selection.runs ?? []) await run(tools, timed);
        if (selection.checkErrors !== false)
          assert.deepEqual(errors, [], "No browser console errors or uncaught page errors");
        if (selection.recordErrors) record("console and page errors");
        if (responses)
          console.log(`TIMING ${persona} ${stage.activeCase}\n${responseSummary(responses())}`);
        const traceName = `${stage.activeCase}${focus === "chart-sizing" ? "-chart-sizing" : ""}.zip`;
        await context.tracing.stop(
          selection.trace ? { path: join(stage.root, traceName) } : undefined,
        );
        await context.close();
        if (selection.saveCheckpoint !== false) await checkpoint();
      } catch (error) {
        // Firefox never reports some page-aborted save-progress polls; skip those old entries.
        if (netLog)
          console.log(
            "NET_OPEN_AT_FAILURE " +
              JSON.stringify(
                [...openApi].map(([r, at]) => netEntry(r, at)).filter((e) => e.ms < 60000),
              ),
          );
        await page
          .screenshot({
            path: join(stage.root, `failure-${engine}-${theme}-${width}.png`),
            fullPage: true,
          })
          .catch(() => {});
        await context.tracing
          .stop({ path: join(stage.root, `failure-${engine}-${theme}-${width}.zip`) })
          .catch(() => {});
        await context.close();
        throw new Error(`${persona} ${engine} ${theme} ${width}: ${error.stack}`, { cause: error });
      }
    }
}
