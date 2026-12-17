import assert from "node:assert/strict";
import { forward, fullBodyRequestHeaders, hold, replacementHeaders, settleTasks } from "./held.mjs";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { fixtureContext } from "./suites.mjs";
import { networkIdle } from "./idle.mjs";

const runId = "a".repeat(32);
const profile = {
  adapter: { id: "fixture-review", display_name: "Fixture reviewer" },
  model: "fixture-review-model",
  effort: "high",
};
const gate = { state: "ready", reason: null };
const clock = new Date("2026-11-22T10:00:00Z");

export async function runWeeklyReview({
  page: shared,
  base,
  persona,
  theme,
  expect,
  record,
  snap,
}) {
  // page.clock belongs to the whole browser context, so the controlled clock gets its own context.
  const context = await fixtureContext(
    shared.context().browser(),
    persona,
    theme,
    shared.viewportSize(),
  );
  const page = await context.newPage(),
    errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/*", (route) =>
    route.request().url().startsWith(base) ? route.continue() : route.abort("blockedbyclient"),
  );
  const go = async (path) => {
    await page.goto(base + path);
    await expect(page.locator(".content h1").first()).toBeVisible();
    await networkIdle(page);
  };
  const status = {
    enabled: false,
    day: "Monday",
    active: null,
    history: [],
    next_offset: null,
    gate,
    agent_pause: null,
  };
  const weekly = "**/api/review/weekly*",
    schedule = "**/api/settings/weekly-review",
    agent = "**/api/agent-status";
  const saves = [],
    actions = [];
  let inherited = false;
  await page.route(
    agent,
    forward(
      page,
      async (response, route) => {
        await route.fulfill({
          response,
          headers: replacementHeaders(response.headers()),
          json: { ...(await response.json()), reviewer: { ...gate, ...profile, inherited } },
        });
      },
      {
        failures: errors,
        fetch: (request) => ({ headers: fullBodyRequestHeaders(request.headers()) }),
      },
    ),
  );
  await page.route(weekly, (route) => {
    if (route.request().method() === "POST") {
      actions.push(route.request().postDataJSON());
      status.active = {
        run_id: runId,
        state: "waiting",
        reason: "Waiting for foreground work",
        checked: 3,
        issues: 0,
        batch_count: 4,
        committed_batches: 1,
        adapter: "fixture-review",
        model: profile.model,
        effort: profile.effort,
      };
      return route.fulfill({ json: { run_id: runId } });
    }
    return route.fulfill({ json: status });
  });
  await page.route(schedule, (route) => {
    const body = route.request().postDataJSON();
    saves.push(body);
    Object.assign(status, { enabled: body.enabled, day: body.day });
    return route.fulfill({ json: { enabled: body.enabled, day: body.day } });
  });
  try {
    await page.clock.install({ time: clock });
    await go("review");
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    const settings = page.getByRole("dialog", { name: "Settings" });
    await expect(
      settings.getByText("Fixture reviewer · fixture-review-model · high", { exact: true }),
    ).toBeVisible();
    await settings.getByLabel("Run a review every week").check();
    await settings.getByLabel("Day", { exact: true }).selectOption("Thursday");
    await settings.getByRole("button", { name: "Save changes" }).click();
    await expect(settings).toHaveCount(0);
    assert.deepEqual(
      saves.map(({ enabled, day }) => ({ enabled, day })),
      [{ enabled: true, day: "Thursday" }],
    );
    assert.match(saves[0].request_id, /^[a-f0-9]{32}$/);
    inherited = true;
    await go("review");
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await expect(settings.getByText("Same as adding")).toBeVisible();
    await expect(settings.getByLabel("Name", { exact: true })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(settings).toHaveCount(0);
    await page.getByRole("button", { name: "Weekly review", exact: true }).click();
    await page.clock.pauseAt(new Date((await page.evaluate(() => Date.now())) + 1000));
    await page.getByRole("button", { name: "Review now" }).click();
    await expect(page.getByText("Waiting for foreground work", { exact: true })).toBeVisible();
    assert.equal(actions[0].action, "start");
    await snap("weekly-review-waiting", { target: page });
    status.agent_pause = {
      kind: "usage_limit",
      reason: "Fixture limit",
      resumes_at: new Date((await page.evaluate(() => Date.now())) + 4500).toISOString(),
    };
    await settleTasks(page);
    await page.clock.runFor(2000);
    await expect(page.getByRole("heading", { name: "Paused for usage limit" })).toBeVisible();
    await expect(page.getByText(/Next automatic retry/)).toBeVisible();
    await snap("weekly-review-usage", { target: page });
    await page.clock.runFor(3000);
    await expect(page.getByText(/The retry time has passed/)).toBeVisible();
    await expect(page.getByText(/Next automatic retry/)).toHaveCount(0);
    status.agent_pause = {
      kind: "auth",
      reason: "Fixture sign-in",
      resumes_at: "2026-11-22T10:30:00Z",
    };
    await settleTasks(page);
    await page.clock.runFor(2000);
    await expect(page.getByText("make agent-login ROLE=review")).toBeVisible();
    await expect(page.getByText(/Sign in to Fixture reviewer/)).toBeVisible();
    status.agent_pause = null;
    Object.assign(status.active, {
      state: "failed",
      stage: "summary",
      retry_action: "retry-summary",
      reason: "Fictional report retry",
    });
    await settleTasks(page);
    await page.clock.runFor(2000);
    await page.getByRole("button", { name: "Retry summary" }).click();
    await expect.poll(() => actions.at(-1).action).toBe("retry-summary");
    assert.equal(actions.at(-1).run_id, runId);
    record("weekly-review-settings-and-wait-states");
    status.active = null;
    status.agent_pause = null;
    const issue = "b".repeat(32),
      source = "c".repeat(32);
    const issueHref = base + "queue/?review_issue_id=" + issue;
    status.history = [
      {
        run_id: runId,
        status: "completed",
        ended: clock.toISOString(),
        period: ["2026-11-09", "2026-11-15"],
        adapter: "fixture-review",
        model: profile.model,
        effort: profile.effort,
        checked: 36,
        issues: 1,
        carried: 1,
        rule_proposals: 0,
        report: {
          fine: [{ number: 1, reason: "The balances agree.", lines: [source] }],
          decisions: [
            {
              number: 2,
              id: "d".repeat(32),
              issue_id: issue,
              href: new URL(issueHref).pathname + new URL(issueHref).search,
              source_href: base + "api/review/sources/" + source,
              status: "open",
              title: "Blue Kite Books",
              first_raised: "2026-11-09T10:00:00Z",
              decide: "Was the invoice in EUR or USD?",
              evidence: [],
            },
          ],
          patterns: [
            {
              number: 3,
              note: "<strong>Two receipt dates moved.</strong>",
              suggested_change: "Show the receipt time zone.",
            },
          ],
        },
      },
    ];
    await settleTasks(page);
    await page.clock.runFor(2000);
    await page.getByRole("button", { name: "View report", exact: true }).first().click();
    const decisions = page.getByRole("region", { name: "Decisions", exact: true });
    await expect(
      decisions.getByRole("link", { name: "Blue Kite Books", exact: true }),
    ).toHaveAttribute("href", new URL(issueHref).pathname + new URL(issueHref).search);
    await expect(decisions.locator("li")).toHaveAttribute("value", "2");
    await expect(decisions.getByText(/Raised before/)).toBeVisible();
    await expect(page.getByText("<strong>Two receipt dates moved.</strong>")).toBeVisible();
    const bounds = await decisions.boundingBox(),
      fine = await page.getByRole("region", { name: "What was fine" }).boundingBox();
    if (page.viewportSize().width > 760) assert.ok(fine.x >= bounds.x + bounds.width);
    else assert.ok(fine.y >= bounds.y + bounds.height);
    assert.ok(
      await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
      "Report fits the viewport",
    );
    assert.deepEqual(errors, []);
    await snap("weekly-review-report", { target: page });
    record("weekly-review-report-links-carry-over");
  } finally {
    await context.close();
  }
}

export async function runWeeklyReviewIssue({
  persona,
  page,
  base,
  expect,
  go,
  control,
  refresh,
  record,
  snap,
  quiesce,
}) {
  await quiesce();
  await control("reset-review", {});
  const purchase = await control("add-result", { prepared: true });
  await go("queue/?draft=" + purchase.id);
  const entries = page.getByRole("region", { name: "Prepared entries" });
  await expect(entries).toContainText("Copper Finch meal", { timeout: 30000 });
  const dates = entries.getByRole("button", { name: /Save for/ });
  await expect(dates).toHaveCount(2);
  await expect(dates.nth(1)).toContainText(/3 Nov|Nov 3/);
  await dates.nth(1).click();
  const purchaseState = async () =>
    await (await page.request.get(base + "api/drafts/" + purchase.id)).json();
  await expect.poll(async () => (await purchaseState()).state, { timeout: 30000 }).toBe("added");
  const savedPurchase = await purchaseState();
  assert.equal(savedPurchase.runs.length, 0);
  assert.match(savedPurchase.questions[0].answer, /2026-11-03/);
  record("queue-prepared-entry-saves-without-an-agent-turn");
  await quiesce();
  await control("reset-review", {});
  const fact = await control("weekly-review-issue", { fact: true });
  const agentStatus = "**/api/agent-status";
  const draftsList = "**/api/drafts?include_added=true&include_review=true";
  const paused = forward(
    page,
    async (response, route) => {
      const data = await response.json();
      data.reviewer.agent_pause = {
        kind: "usage_limit",
        resumes_at: new Date(Date.now() + 3600000).toISOString(),
      };
      await route.fulfill({
        response,
        headers: replacementHeaders(response.headers()),
        json: data,
      });
    },
    { fetch: (request) => ({ headers: fullBodyRequestHeaders(request.headers()) }) },
  );
  const waiting = forward(
    page,
    async (response, route) => {
      const data = await response.json();
      data.review.items.find((item) => item.id === fact.id).followup = "waiting";
      await route.fulfill({
        response,
        headers: replacementHeaders(response.headers()),
        json: data,
      });
    },
    { fetch: (request) => ({ headers: fullBodyRequestHeaders(request.headers()) }) },
  );
  await page.route(agentStatus, paused);
  await page.route(draftsList, waiting);
  try {
    await go("queue/");
    const notice = page.locator("aside.live-notice").filter({ hasText: "Reviewer paused" });
    await expect(notice).toContainText("One answer is waiting");
    await expect(notice).toContainText("Next automatic retry");
    const rows = await notice
      .locator("strong, p")
      .evaluateAll((nodes) => nodes.map((node) => node.getBoundingClientRect().toJSON()));
    assert.equal(rows.length, 3);
    assert.ok(
      rows.every((row, i) => row.left === rows[0].left && (!i || row.top > rows[i - 1].bottom)),
    );
    await snap("queue-paused-reviewer");
    record("queue-reviewer-retry-lines-aligned");
  } finally {
    await quiesce();
    await page.unroute(agentStatus, paused);
    await page.unroute(draftsList, waiting);
  }
  await go("queue/?review_issue_id=" + fact.id);
  const factCard = page.getByRole("article", { name: "Review item" });
  await expect(factCard.getByText(/The saved payment date is correct/)).toBeVisible();
  await expect(factCard.getByRole("button", { name: "Approve and save" })).toHaveCount(0);
  const confirmationRequest = page.waitForResponse((res) =>
    res.url().includes("/issues/" + fact.id + "/keep/"),
  );
  await factCard.getByRole("button", { name: "Confirm and close", exact: true }).click();
  const confirmationResponse = await confirmationRequest;
  assert.ok(confirmationResponse.ok(), await confirmationResponse.text());
  assert.deepEqual(Object.keys(confirmationResponse.request().postDataJSON()), ["confirm"]);
  await expect(factCard.getByText("1 finding closed", { exact: true })).toBeVisible();
  record("weekly-review-confirmation-closes-without-an-edit-or-agent");
  await quiesce();
  await control("reset-review", {});
  const prepared = await control("weekly-review-issue", { prepared: true });
  await go("queue/?review_issue_id=" + prepared.id);
  const options = page.getByRole("article", { name: "Review item" });
  await expect(options.getByRole("region", { name: "Payment option 1" })).toContainText(
    "Meadow receipt → Paper Kite Workshop",
  );
  await expect(options.getByRole("region", { name: "Payment option 2" })).toContainText(
    "Meadow receipt → Paper Kite Cafe",
  );
  await expect(options.getByText(/These replies go/)).toHaveCount(0);
  const selected = page.waitForResponse((res) =>
    res.url().includes(`/entries/${prepared.entry_id}/corrections/`),
  );
  await options.getByRole("button", { name: "Save option 2 and close" }).click();
  const savedChoice = await selected;
  assert.ok(savedChoice.ok(), await savedChoice.text());
  assert.equal(savedChoice.request().postDataJSON().proposal.entry.description, "Paper Kite Cafe");
  await expect(options.getByText("1 finding closed", { exact: true })).toBeVisible();
  await expect(options.getByRole("button", { name: "Save option 2 and close" })).toHaveCount(0);
  record("weekly-review-prepared-choice-saves-without-a-reply");
  await quiesce();
  await control("reset-review", {});
  // Only Asha has the shared purchase, repayment and receipt used by recent-doubts.
  if (persona === "asha") {
    await control("recent-doubts", { structured: true });
    await go("review/");
    const transfer = page.locator('.review-card[data-kind="doubt"]').filter({
      hasText: "Which purchase did this payment repay?",
    });
    await expect(transfer.getByRole("button", { name: "Choose a category" })).toHaveCount(0);
    await expect(transfer.getByRole("button", { name: "It was for something else" })).toBeVisible();
    await expect(page.getByText("Check the receipt components against the payment.")).toHaveCount(
      0,
    );
    const matchRequest = page.waitForResponse((res) => res.url().endsWith("/api/review/actions"));
    await transfer
      .getByRole("button", { name: /Match Advance for Dev Sen shared supplies/ })
      .click();
    const matched = await matchRequest;
    assert.ok(matched.ok(), await matched.text());
    assert.ok(matched.request().postDataJSON().other_id);
    await expect(transfer).toHaveCount(0);
    await page.getByRole("button", { name: "Change history" }).click();
    await expect(page.getByText(/Only the components differ by one minor unit/)).toBeVisible();
    record("repayment-match-and-rounding-history");
    await quiesce();
    await control("reset-review", {});
  }
  if (process.env.BROWSER_FOCUS === "prepared") return;
  const manual = await control("weekly-review-issue", { confirmation: true });
  await go("queue/?review_issue_id=" + manual.id);
  const confirmation = page.getByRole("article", { name: "Review item" });
  await expect(confirmation.getByText(/earlier review decision/)).toBeVisible();
  await expect(
    confirmation.getByRole("button", { name: /Retry edit|Request edit|Approve/ }),
  ).toHaveCount(0);
  const longChoice = confirmation.getByRole("button", { name: /Keep the shop name printed/ });
  await expect(longChoice).toBeVisible();
  await expect(longChoice).toHaveCSS("white-space", "normal");
  assert.ok(
    await longChoice.evaluate(
      (el) =>
        el.scrollWidth <= el.clientWidth + 1 &&
        document.documentElement.scrollWidth <= innerWidth + 1,
    ),
  );
  await expect(confirmation.getByRole("link", { name: "Edit entry" })).toBeVisible();
  await confirmation.getByText("Fill in a payment detail", { exact: true }).click();
  await confirmation.getByRole("link", { name: "Date", exact: true }).click();
  await expect(page.locator('[data-check-field="entry.date"]')).toBeFocused();
  await expect(page.getByRole("complementary", { name: "Review context" })).toContainText(
    "After saving you can close the findings this change resolves.",
  );
  await expect(
    page.getByRole("article", { name: "Edit entry" }).getByLabel("Description", { exact: true }),
  ).toHaveValue(manual.saved);
  record("weekly-review-manual-confirmation-wraps-choices-and-opens-entry");
  await quiesce();
  await control("reset-review", {});
  const direct = await control("weekly-review-issue", { with_notes: true, legacy_text: true });
  await go("queue/?review_issue_id=" + direct.id);
  const directCard = page.getByRole("article", { name: "Review item" });
  await expect(
    directCard.getByText(
      new RegExp(
        `your hand change moves ${direct.saved} and the balance check to the next day`,
        "i",
      ),
    ),
  ).toBeVisible();
  await expect(directCard).not.toContainText(/\b[a-f0-9]{8,40}\b/i);
  record("weekly-review-legacy-text-resolves-ids-without-repeating-names");
  await directCard.getByRole("button", { name: "Wait for evidence" }).click();
  await expect(directCard.getByRole("button", { name: "Resume review" })).toBeVisible();
  await go("queue/");
  await page.getByRole("region", { name: "Waiting for evidence" }).getByRole("link").click();
  await expect(directCard.getByRole("button", { name: "Resume review" })).toBeVisible();
  await expect(directCard.getByRole("button", { name: "Approve and save" })).toHaveCount(0);
  await directCard.getByRole("button", { name: "Resume review" }).click();
  const summary = directCard.getByRole("region", { name: "Suggested fix" });
  await expect(
    summary.getByText("Meadow receipt → Paper Kite Workshop", { exact: true }),
  ).toBeVisible();
  const note = "The receipt confirms the shop name.";
  await expect(summary.getByText(note, { exact: true })).toBeVisible();
  const correction = page.waitForResponse(
    (res) => res.url().includes(`/entries/${direct.entry_id}/corrections/`) && res.ok(),
  );
  void correction.catch(() => {});
  await directCard.getByRole("button", { name: "Approve and save", exact: true }).click();
  const saved = await correction;
  const result = await saved.json();
  assert.deepEqual(result.changed, ["description", "notes"]);
  assert.equal(saved.request().postDataJSON().review_suggestion_id, direct.suggestion_id);
  const audit = await page.request.get(base + "api/review/sources/" + result.audit_id);
  assert.ok(audit.ok(), await audit.text());
  const { before, after } = await audit.json();
  assert.deepEqual(after, {
    ...before,
    description: "Paper Kite Workshop",
    notes: [...before.notes, note],
  });
  await expect(directCard.getByText("1 finding closed", { exact: true })).toBeVisible();
  record("weekly-review-shows-and-applies-exactly-the-description-and-note-changes");
  await quiesce();
  await control("reset-review", {});
  const hidden = await control("weekly-review-issue", { move_evidence: true });
  await go("queue/?review_issue_id=" + hidden.id);
  await expect(directCard.getByText(/Changing the date can move filed evidence/)).toBeVisible();
  await expect(
    directCard.getByRole("button", { name: "Approve and save", exact: true }),
  ).toHaveCount(0);
  const edit = directCard.getByRole("button", { name: "Edit first", exact: true });
  await expect(edit).toBeEnabled();
  const checked = await page.request.get(
    base + `api/review/issues/${hidden.id}/suggestion/${hidden.suggestion_id}`,
  );
  assert.ok(checked.ok(), await checked.text());
  const { form, version } = await checked.json();
  const refused = await page.request.post(
    base + `api/entries/${hidden.entry_id}/corrections/${crypto.randomUUID().replaceAll("-", "")}`,
    {
      data: {
        proposal: form,
        version,
        review_issue_id: hidden.id,
        review_suggestion_id: hidden.suggestion_id,
        review_direct: true,
        approved_accounts: [],
      },
    },
  );
  assert.equal(refused.status(), 409, await refused.text());
  assert.match((await refused.json()).detail, /Changing the date can move filed evidence/);
  record("weekly-review-requires-the-editor-for-a-change-with-unshown-evidence-effects");
  await quiesce();
  await control("reset-review", {});
  const stale = await control("weekly-review-issue", { carried: true, notes_only: true });
  await go("queue/?review_issue_id=" + stale.id);
  const stalePath = `**/api/entries/${stale.entry_id}/corrections/*`;
  const concurrentEdit = async (route) => {
    const { version, proposal } = route.request().postDataJSON();
    proposal.entry.notes = ["A newer owner note."];
    const response = await route.fetch({
      url: route
        .request()
        .url()
        .replace(/[^/]+$/, "d".repeat(32)),
      postData: { version, proposal, approved_accounts: [] },
    });
    assert.equal(response.status(), 200, await response.text());
    expectInjectedHttp(page, route.request().url(), 409);
    await route.fallback();
  };
  await page.route(stalePath, concurrentEdit);
  try {
    await directCard.getByRole("button", { name: "Approve and save", exact: true }).click();
    await expect(
      directCard.getByText("The saved record changed. Request a fresh preview before saving."),
    ).toBeVisible();
    await expect(
      directCard.getByRole("button", { name: "Approve and save", exact: true }),
    ).toHaveCount(0);
  } finally {
    await page.unroute(stalePath, concurrentEdit);
  }
  await directCard.getByRole("button", { name: "Explain more", exact: true }).click();
  const question = directCard.getByLabel("What’s unclear? (optional)", { exact: true });
  const ask = directCard.getByRole("button", { name: "Ask reviewer" });
  await expect(question).toBeFocused();
  await expect(ask).toBeEnabled();
  await question.fill("Will the date affect the statement balance?");
  const queue = "**/api/drafts?include_added=true&include_review=true";
  const heldReply = await hold(page, queue, { transform: (body) => body });
  const explained = page.waitForResponse(
    (res) => res.url().includes(`/issues/${stale.id}/explain/`) && res.ok(),
  );
  void explained.catch(() => {});
  try {
    await ask.click();
    assert.deepEqual((await explained).request().postDataJSON(), {
      text: "Will the date affect the statement balance?",
    });
    await heldReply.ready;
    await expect(directCard.getByText("Waiting for the reviewer", { exact: true })).toBeVisible();
    await expect(question).toHaveCount(0);
  } finally {
    await heldReply.release();
  }
  const replyError = "The reviewer's reply couldn't be used";
  let replyId,
    failure = replyError;
  const failedReply = forward(
    page,
    async (response, route) => {
      const data = await response.json(),
        item = data.review.items.find((item) => item.id === stale.id);
      replyId = item.reply_id;
      if (failure) Object.assign(item, { followup: "failed", reason: failure });
      await route.fulfill({
        response,
        headers: replacementHeaders(response.headers()),
        json: data,
      });
    },
    { fetch: (request) => ({ headers: fullBodyRequestHeaders(request.headers()) }) },
  );
  await page.route(queue, failedReply);
  try {
    const row = page.locator(`a.draft-row[href$="?review_issue_id=${stale.id}"]`);
    // Hold the desktop list steady as the failed reply arrives.
    const visible = await row.isVisible();
    if (visible) await row.focus();
    await refresh();
    await expect(directCard.getByText(replyError + ".", { exact: true })).toBeVisible();
    await expect(row).toContainText(replyError + ".");
    if (visible) {
      await expect(row).toBeFocused();
      await row.blur();
    }
    failure = "The fictional reviewer timed out.";
    await refresh();
    await expect(directCard.getByText(`${replyError}. ${failure}`, { exact: true })).toBeVisible();
    assert.match(replyId, /^[a-f0-9]{32}$/);
    const retryPath = `/api/review/issues/${stale.id}/retry/${replyId}`;
    const resumeReply = (route) => {
      failure = undefined;
      return route.continue();
    };
    await page.route("**" + retryPath, resumeReply);
    const retried = page.waitForResponse((response) => response.url().endsWith(retryPath));
    void retried.catch(() => {});
    try {
      const retry = directCard.getByRole("button", { name: "Retry", exact: true });
      await expect(retry).toHaveCount(1);
      await retry.click();
      const response = await retried;
      assert.deepEqual(response.request().postDataJSON(), {});
      assert.ok(response.ok(), await response.text());
      await expect(directCard.getByText("Waiting for the reviewer", { exact: true })).toBeVisible();
      await expect(retry).toHaveCount(0);
    } finally {
      await page.unroute("**" + retryPath, resumeReply);
    }
  } finally {
    await page.unroute(queue, failedReply);
  }
  record("weekly-review-stale-apply-explain-more-and-failed-reply-retry");
  await quiesce();
  await control("reset-review", {});
  const grouped = await control("weekly-review-issue", { duplicate: true, with_notes: true });
  await go("queue/");
  const queueLinks = page.locator('a[href*="?review_issue_id="]');
  await expect(
    page
      .getByRole("region", { name: "Needs you" })
      .getByRole("link", { name: new RegExp(grouped.saved) })
      .and(queueLinks),
  ).toHaveCount(1);
  await go("queue/?review_issue_id=" + grouped.duplicate);
  const card = page.getByRole("article", { name: "Review item" });
  const firstTitle = "Confirm the shop on the receipt",
    secondTitle = "The receipt linked to Meadow receipt shows the next…";
  const first = card.getByRole("region", { name: firstTitle, exact: true }),
    finding = card.getByRole("region", { name: secondTitle, exact: true });
  await expect(first.getByRole("heading", { name: firstTitle, exact: true })).toBeVisible();
  await expect(finding.getByRole("heading", { name: secondTitle, exact: true })).toBeVisible();
  await expect(first.getByText("1 of 2", { exact: true })).toBeVisible();
  await expect(finding.getByText("2 of 2", { exact: true })).toBeVisible();
  await expect(
    card.getByRole("heading", { name: grouped.saved }).getByRole("link"),
  ).toHaveAttribute("href", new RegExp("entry=" + grouped.entry_id));
  await expect(finding.getByRole("listitem")).toHaveCount(3);
  await expect(card.getByRole("checkbox", { name: /Also close/ })).toHaveCount(0);
  await expect(finding).not.toContainText(/[a-f0-9]{16}/i);
  await expect(finding.getByRole("link", { name: grouped.saved })).toHaveCount(2);
  for (const point of [first, finding]) {
    await expect(point.getByRole("link", { name: "Audit line", exact: true })).toHaveAttribute(
      "href",
      /\/api\/review\/sources\/[a-f0-9]{32}$/,
    );
  }
  const suggestion = first.getByRole("region", { name: "Suggested fix", exact: true });
  await expect(
    suggestion.getByText("Meadow receipt → Paper Kite Workshop", { exact: true }),
  ).toBeVisible();
  await expect(
    suggestion.getByText("The receipt confirms the shop name.", { exact: true }),
  ).toBeVisible();
  await expect(
    suggestion.getByText("Amounts and accounts unchanged", { exact: true }),
  ).toBeVisible();
  assert.ok(
    await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
    "Grouped card fits the viewport",
  );
  await snap("weekly-review-grouped-card");
  record("weekly-review-grouped-suggestion-shows-the-description-and-note-changes");
  await finding.getByRole("button", { name: "Answer", exact: true }).click();
  const heldAnswer = finding.getByLabel("Your answer"),
    heldSend = finding.getByRole("button", { name: "Send answer" });
  const heldGroup = await hold(page, queue, {
    limit: 10000,
    transform: (body) => {
      const data = JSON.parse(body);
      data.review.items = data.review.items.filter((row) => row.id !== grouped.id);
      data.review.needs_you += 100; // The live subtitle confirms this snapshot reached the app.
      return JSON.stringify(data);
    },
  });
  try {
    await refresh();
    await heldGroup.ready;
    await heldAnswer.fill("It was paid the next morning.");
    await heldSend.hover();
    const before = await heldSend.boundingBox();
    await heldGroup.release();
    await expect(page.getByText(/10\d need your attention$/)).toBeVisible();
    await expect(heldAnswer).toHaveValue("It was paid the next morning.");
    await expect(heldAnswer).toBeFocused();
    await expect(heldSend).toBeEnabled();
    const after = await heldSend.boundingBox();
    for (const axis of ["x", "y"]) assert.ok(Math.abs(after[axis] - before[axis]) <= 2, axis);
  } finally {
    await heldGroup.release();
  }
  await finding.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(heldAnswer).toHaveCount(0);
  await refresh();
  await networkIdle(page);
  const afterKeep = await hold(page, queue, {
    limit: 10000,
    transform: (body) => body,
    accept: (body) => !JSON.parse(body).review.items.some((row) => row.id === grouped.duplicate),
  });
  try {
    const kept = page.waitForRequest(
      (request) => request.url().includes("/keep/") && request.method() === "POST",
    );
    void kept.catch(() => {});
    await finding.getByRole("button", { name: "Keep as is", exact: true }).click();
    assert.ok((await kept).url().includes("/issues/" + grouped.duplicate + "/keep/"));
    await expect(page.getByRole("dialog", { name: "Keep as is" })).toHaveCount(0);
    await afterKeep.ready;
    await expect(finding).toHaveCount(0);
    await expect(first).toBeVisible();
    await expect(first.getByText("1 of 2", { exact: true })).toHaveCount(0);
    await expect(
      card.getByText("1 finding closed, 1 left on this expense", { exact: true }),
    ).toBeVisible();
    await expect(first.getByRole("heading", { name: firstTitle, exact: true })).toBeFocused();
  } finally {
    await afterKeep.release();
  }
  record("weekly-review-groups-stored-findings-and-keeps-decisions-separate");
  const choice = page.waitForResponse(
    (res) =>
      res.url().includes(`/issues/${grouped.id}/answer/`) && res.request().method() === "POST",
  );
  void choice.catch(() => {});
  await first.getByRole("button", { name: "Keep the recorded shop", exact: true }).click();
  const answer = await choice;
  assert.ok(answer.ok(), await answer.text());
  assert.deepEqual(answer.request().postDataJSON(), { text: "Keep the recorded shop" });
  const { audit_id: answerId } = await answer.json();
  const answerSource = await page.request.get(base + "api/review/sources/" + answerId);
  assert.ok(answerSource.ok(), await answerSource.text());
  const message = await answerSource.json();
  assert.equal(message.review_issue_id, grouped.id);
  assert.equal(message.actor, "user");
  assert.equal(message.text, "Keep the recorded shop");
  record("weekly-review-choice-sends-owner-answer");
  await quiesce();
  await control("reset-review", {});
  const pair = await control("weekly-review-issue", { duplicate: true, same_edit: true });
  await go("queue/?review_issue_id=" + pair.id);
  const both = first.getByRole("checkbox", { name: /Also close/ });
  await expect(both).not.toBeChecked();
  await both.check();
  const linked = page.waitForResponse((res) =>
    res.url().includes("/issues/" + pair.duplicate + "/keep/"),
  );
  void linked.catch(() => {});
  await first.getByRole("button", { name: "Approve and close both" }).click();
  const closed = await linked;
  assert.ok(closed.ok(), await closed.text());
  assert.match(closed.request().postDataJSON().covered_by, /^[a-f0-9]{32}$/);
  await expect(first).toHaveCount(0);
  record("weekly-review-one-checked-correction-closes-matching-pair-by-choice");
  await quiesce();
  await control("reset-review", {});
  const bulk = await control("weekly-review-issue", { duplicate: true });
  await go("queue/?review_issue_id=" + bulk.id);
  const bulkKeep = card.getByRole("button", { name: "Keep all as is", exact: true });
  const bulkRequests = [];
  const bulkRoute = `**/api/review/issues/${bulk.duplicate}/keep/*`;
  const interrupted = async (route) => {
    bulkRequests.push(route.request().url());
    if (bulkRequests.length === 1) {
      const result = await route.fetch();
      assert.equal(result.status(), 200);
      await route.fulfill({ status: 200, contentType: "application/json", body: "" });
    } else await route.continue();
  };
  await page.route(bulkRoute, interrupted);
  const firstKeep = page.waitForResponse(
    (res) => res.url().includes(`/issues/${bulk.id}/keep/`) && res.ok(),
  );
  void firstKeep.catch(() => {});
  try {
    await bulkKeep.click();
    await firstKeep;
    const retry = card.getByRole("button", { name: "Retry Keep all" });
    await expect(retry).toBeEnabled();
    const secondKeep = page.waitForResponse(
      (res) => res.url().includes(`/issues/${bulk.duplicate}/keep/`) && res.ok(),
    );
    void secondKeep.catch(() => {});
    await retry.click();
    assert.equal((await (await secondKeep).json()).replayed, true);
    assert.equal(bulkRequests[0], bulkRequests[1]);
    await expect(card.getByText("2 findings closed", { exact: true })).toBeVisible();
    await expect(queueLinks).toHaveCount(0);
    record("weekly-review-keep-all-replays-the-second-verdict-after-a-lost-response");
  } finally {
    await page.unroute(bulkRoute, interrupted);
  }
  await quiesce();
  await control("reset-review", {});
  const rule = await control("weekly-review-issue", { rule: true });
  await go("queue/?review_issue_id=" + rule.id);
  await card.getByRole("button", { name: "Edit first", exact: true }).click();
  const ruleEditor = page.getByRole("dialog", { name: "Edit rule" });
  const ruleBanner = ruleEditor.getByRole("region", { name: "Weekly review suggestion" });
  await expect(ruleBanner).toContainText(/Adds 1 note.*amounts and accounts unchanged/);
  await expect(ruleBanner).toContainText("Save to apply it and close the finding.");
  await expect(ruleEditor.getByLabel("Notes")).toHaveValue("The payment repeats each month.");
  await ruleEditor.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(ruleEditor).toHaveCount(0);
  const ruleSave = page.waitForResponse(
    (res) => res.url().includes("/rules/operations/") && res.ok(),
  );
  void ruleSave.catch(() => {});
  await card.getByRole("button", { name: "Approve rule change", exact: true }).click();
  const ruleBody = (await ruleSave).request().postDataJSON();
  assert.equal(ruleBody.rule_id, rule.target);
  assert.equal(ruleBody.review_suggestion_id, rule.suggestion_id);
  await expect(card.getByText("1 finding closed", { exact: true })).toBeVisible();
  record("weekly-review-rule-edit-first-opens-the-prefilled-banner-and-apply-closes");
  await quiesce();
  await control("reset-review", {});
  const seed = await control("weekly-review-issue", { carried: true, with_notes: true });
  const url = "queue/?review_issue_id=" + seed.id;
  const issue = page.getByRole("article", { name: "Review item" });
  const cappedQueue = forward(
    page,
    async (response, route) => {
      const payload = await response.json();
      const item = payload.review.items.find((row) => row.id === seed.id);
      if (item) {
        item.followup = "capped";
        item.latest_reply =
          "The receipt shows the workshop name. " +
          "The invoice confirms the same shop and date. ".repeat(10) +
          "The payment stays unchanged.";
        item.finding_title = "Shop name needs confirmation";
        item.points = ["The shop name on the receipt is unclear."];
        item.evidence = [
          { path: "Bills/workshop-receipt.jpg", href: base + "bills/workshop-receipt.jpg" },
          { path: "Bills/missing.csv", href: base + "bills/missing.csv" },
          {
            path: "Bills/CardStatement-2026-10-31.pdf",
            href: base + "bills/CardStatement-2026-10-31.pdf#page=2",
          },
        ];
      }
      await route.fulfill({
        response,
        headers: replacementHeaders(response.headers()),
        json: payload,
      });
    },
    { fetch: (request) => ({ headers: fullBodyRequestHeaders(request.headers()) }) },
  );
  try {
    // This queue response invents its own evidence. Supply the matching HEAD
    // responses too, and let the real missing file go through to the server.
    const present =
      /\/bills\/(workshop-receipt\.jpg|CardStatement-2026-10-31\.pdf)\?availability=1$/;
    await page.route(present, (route) =>
      route.request().method() === "HEAD"
        ? route.fulfill({ status: 204, headers: { "X-Evidence-Available": "yes" } })
        : route.continue(),
    );
    await page.route(queue, cappedQueue);
    try {
      await go(url);
      await expect(
        issue.getByRole("heading", { name: "Shop name needs confirmation", exact: true }),
      ).toBeVisible();
      await expect(issue.getByText(/Evidence unavailable/)).toBeVisible();
      await expect(issue.getByRole("link", { name: "Download spreadsheet" })).toHaveCount(0);
      await expect(issue.getByRole("link", { name: "Receipt photo", exact: true })).toHaveAttribute(
        "href",
        base + "bills/workshop-receipt.jpg",
      );
      await expect(
        issue.getByRole("link", { name: "Card statement, page 2", exact: true }),
      ).toHaveAttribute("href", base + "bills/CardStatement-2026-10-31.pdf#page=2");
      await expect(issue.getByText(/reached ten replies/)).toContainText(
        "Replies resume next week",
      );
      await expect(issue.getByRole("button", { name: "Answer", exact: true })).toBeDisabled();
      await expect(issue.getByRole("button", { name: "Explain more", exact: true })).toBeDisabled();
      await expect(issue.getByRole("button", { name: "Keep as is", exact: true })).toBeEnabled();
      await expect(issue.getByRole("button", { name: "Retry", exact: true })).toHaveCount(0);
      const explanation = issue.locator(".weekly-reply");
      await expect(explanation.getByRole("heading", { name: "Why this change" })).toBeVisible();
      await expect(explanation).toContainText("The receipt shows the workshop name.");
      await expect(explanation).not.toContainText("The payment stays unchanged.");
      await explanation.getByRole("button", { name: "Show full reply" }).click();
      await expect(explanation).toContainText("The payment stays unchanged.");
      await explanation.getByRole("button", { name: "Show less" }).click();
      await expect(explanation).not.toContainText("The payment stays unchanged.");
      await snap("weekly-review-reply-cap");
      record("weekly reply cap explains the choices and leaves Keep as is available");
    } finally {
      await page.unroute(queue, cappedQueue);
      await page.unroute(present);
    }
    await go(url);
    await issue.getByRole("button", { name: "Edit first", exact: true }).click();
    const editor = page.getByRole("article", { name: "Edit entry" });
    await expect(editor.getByLabel("Description", { exact: true })).toHaveValue(
      "Paper Kite Workshop",
      { timeout: 15000 },
    );
    const banner = editor.getByRole("region", { name: "Weekly review suggestion" });
    await expect(banner).toContainText(
      /Changes description, Adds 1 note.*amounts and accounts unchanged/i,
    );
    await expect(banner).toContainText(
      "Save to apply it and close the finding. Leaving without saving keeps it open.",
    );
    await snap("weekly-review-entry-suggestion-banner");
    await editor.getByRole("button", { name: "Back to review item" }).click();
    await expect(issue.getByRole("button", { name: "Edit first", exact: true })).toBeVisible();

    await issue.getByRole("button", { name: "Answer", exact: true }).click();
    const answer = issue.getByLabel("Your answer"),
      send = issue.getByRole("button", { name: "Send answer" });
    await answer.fill("");
    await issue.getByLabel("Choose a supporting file").setInputFiles({
      name: "Paper Kite invoice.pdf",
      mimeType: "application/pdf",
      buffer: Buffer.from(
        await (await fetch(base + "__test/blank-pdf", { method: "POST" })).arrayBuffer(),
      ),
    });
    await expect(send).toBeEnabled();
    await answer.fill(
      "Could you check this invoice before using the suggested change? ".repeat(12),
    );
    const textBox = await answer.boundingBox(),
      buttonBox = await send.boundingBox();
    assert.ok(
      buttonBox.y >= textBox.y + textBox.height &&
        buttonBox.x + buttonBox.width <= textBox.x + textBox.width + 2,
    );
    assert.ok(await issue.evaluate((el) => el.scrollWidth <= el.clientWidth + 1));
    await snap("weekly-review-long-answer-attachment");
    await answer.fill("");
    const submitted = page.waitForRequest(
      (request) => request.url().includes("/answer/") && request.method() === "POST",
    );
    await send.click();
    const body = (await submitted).postDataJSON();
    assert.equal(body.text, "");
    assert.match(body.draft_id, /^[a-f0-9]{32}$/);
    await expect(issue.getByText("Conversation", { exact: true })).toBeVisible();
    await snap("weekly-review-attachment");
    await go("explorer/?month=2026-10&entry=" + seed.entry_id);
    await expect(page.getByRole("heading", { name: "Entry history" })).toBeVisible();
    await expect(page.getByText("Owner answer", { exact: true })).toBeVisible();

    await go(url);
    await expect(issue.getByText(/Supporting file attached/)).toBeVisible();
    await expect(issue.getByRole("button", { name: "Keep the recorded shop" })).toHaveCount(0);
    await expect(issue.getByRole("button", { name: "Approve and save" })).toHaveCount(0);
    await quiesce();
    await control("reset-review", {});
    const fresh = await control("weekly-review-issue", { carried: true, with_notes: true });
    await go("queue/?review_issue_id=" + fresh.id);
    await issue.getByRole("button", { name: "Edit first", exact: true }).click();
    await expect(editor.getByLabel("Description", { exact: true })).toHaveValue(
      "Paper Kite Workshop",
      { timeout: 15000 },
    );
    const saved = page.waitForRequest(
      (request) => request.url().includes("/corrections/") && request.method() === "POST",
    );
    await editor.getByRole("button", { name: "Save", exact: true }).click();
    assert.equal((await saved).postDataJSON().review_suggestion_id, fresh.suggestion_id);
    await expect(page.getByRole("heading", { name: "Correction saved", exact: true })).toBeVisible({
      timeout: 120000,
    });
    await go("review");
    await page.getByText("Change history", { exact: true }).click();
    await expect(page.getByText("Correction saved", { exact: true })).toBeVisible();
    record("weekly-review-issue-editor-and-attachment");

    await quiesce();
    await control("reset-review", {});
    const bank = await control("confirmed-balances", { review_link: true });
    const bankFinding = await control("weekly-review-issue", {
      entry_id: bank.entry_id,
      notes_only: true,
    });
    await go("queue/?review_issue_id=" + bankFinding.id);
    const statement = issue.getByRole("link", {
      name: "Cedar Current statement · row 2",
      exact: true,
    });
    await expect(statement).toHaveAttribute("href", /statement_row=1/);
    await statement.click();
    await expect(page.locator("#filed-row-1")).toBeFocused();
    await expect(page.locator("#filed-row-1")).toContainText("CSV · row 2");
    await expect(page.getByRole("link", { name: "Open filed statement" })).toHaveAttribute(
      "href",
      /cedar-statement\.csv$/,
    );
    record("weekly-review-opens-the-matched-row-of-an-uncited-statement");
  } finally {
    await quiesce();
    await control("reset-review", {});
  }
}
