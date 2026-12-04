// Production intake, readers, checklist and verified Apply; only fictional files.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { guard, fetchRoute } from "./held.mjs";

export async function runReaderWorkflows({
  page,
  base,
  persona,
  engine,
  theme,
  width,
  stage,
  expect,
  control,
  go,
  overflow,
  snap,
  record,
  quiesce,
}) {
  const get = async (path) => {
    const response = await fetch(base + "api/" + path);
    assert.ok(response.ok, await response.clone().text());
    return response.json();
  };
  const applyOnly = process.env.BROWSER_READER_APPLY_ONLY === "1";
  for (const extension of applyOnly ? ["csv"] : ["csv", "xlsx", "xls"]) {
    await quiesce();
    await control("reset-workflows", {});
    const config = await control("reader-scenario", {
      extension,
      tag: `${engine}-${theme}-${width}`,
      matching: true,
      pending_match: applyOnly,
    });
    const name = `Fictional-${persona}-${engine}-${theme}-${width}.${extension}`;
    const response = await fetch(base + "__test/reader-file?extension=" + extension, {
      method: "POST",
    });
    assert.ok(response.ok);
    const buffer = Buffer.from(await response.arrayBuffer());
    await go("add/");
    await expect(page.getByLabel("Upload files", { exact: true })).toHaveAttribute(
      "accept",
      new RegExp("\\." + extension),
    );
    await page.getByLabel("Upload files", { exact: true }).setInputFiles({
      name,
      mimeType: extension === "csv" ? "text/csv" : "application/octet-stream",
      buffer,
    });
    await expect(page.locator(".pending-upload")).toHaveCount(0);
    await expect(page.locator(".file-interpretation")).toContainText("Statement");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect
      .poll(
        async () => (await get("statements")).sessions.find((s) => s.original_name === name)?.state,
        { timeout: 30000 },
      )
      .toBe("found");
    let session = (await get("statements")).sessions.find((s) => s.original_name === name);
    assert.equal(session.statement.account, config.account);
    assert.equal(session.statement.readerName, config.reader);
    assert.ok(session.checks.every((c) => c.ok));
    await go("queue/?session=" + session.id);
    await expect(page.getByText("Closing balance", { exact: true })).toBeVisible();
    await expect(page.locator(".statement-total")).toBeVisible();
    await page.getByRole("button", { name: "Review checklist", exact: true }).click();
    await expect(page.locator(".statement-reader")).toContainText(config.reader);
    const [covered, automatic, delayed, unmatched] = session.plan.items;
    assert.deepEqual(
      [covered.rule, automatic.rule, delayed.rule, unmatched.rule],
      ["pre_start", "exact", "needs_you", "needs_you"],
    );
    await expect(page.locator(`[data-serial="${delayed.row.serial}"]`)).toContainText(
      /Is this the same as Invitations on .+\?/,
    );
    const matchChoice = page.getByRole("combobox", {
      name: "Decision for " + delayed.row.description,
      exact: true,
    });
    await expect(matchChoice.locator('option[value="account"]')).toHaveText(
      "Separate · choose an account",
    );
    await matchChoice.selectOption(`match:${delayed.candidates[0].entryId}`);
    await expect(page.locator(`[data-serial="${unmatched.row.serial}"]`)).toContainText(
      "New expense · choose an account",
    );
    await page
      .getByRole("combobox", { name: "Decision for " + unmatched.row.description, exact: true })
      .selectOption("pending");
    await expect(page.getByRole("button", { name: "Review apply", exact: true })).toBeEnabled();
    await page.locator(".statement-automatic > summary").click();
    await expect(page.locator(".statement-automatic")).toContainText("Covered by opening balances");
    await page.locator(".statement-row-details").first().locator("summary").click();
    await expect(page.locator(".statement-row-details").first()).toContainText("balance");
    await overflow("7A " + extension + " bank statement");
    await snap("draft-statement-" + extension);
    await page.getByRole("button", { name: "Review apply", exact: true }).click();
    await expect(page.getByRole("dialog")).toContainText("Closing balance");
    const preview = await get("statements/" + session.id);
    const applying = page.waitForRequest(
      (request) =>
        request.method() === "POST" && request.url().endsWith(`/statements/${session.id}/apply`),
    );
    await page.getByRole("button", { name: "Apply statement", exact: true }).click();
    assert.equal((await applying).postDataJSON()?.checklist_revision, preview.checklist_revision);
    await expect
      .poll(async () => (await get("statements/" + session.id)).state, { timeout: 180000 })
      .toBe("applied");
    session = await get("statements/" + session.id);
    assert.equal(session.result.added, 1);
    assert.equal(session.result.changed, 2);
    assert.ok(session.result.commit_id);
    if (applyOnly) {
      const [confirmed] = session.result.confirmed;
      assert.equal(confirmed.id, automatic.entry_id);
      const link = page.getByRole("link", { name: confirmed.description, exact: true });
      await expect(link).toHaveAttribute("href", new RegExp(`[?&]entry=${confirmed.id}(?:&|$)`));
      await link.click();
      await expect(page.locator("#transaction-inspector")).toContainText(confirmed.description);
    }
    const summary = JSON.parse(
      await readFile(join(stage.ledger, "data/card-statements.json")),
    ).find((s) => s.account === config.account);
    assert.equal(summary.kind, "bank");
    assert.equal(summary["closing-balance"], "965.00");
    assert.equal(summary.members.length, 4);
    assert.equal(session.result.skipped, 1);
    assert.equal(summary.members[0].disposition, "pre-start");
    const entries = JSON.parse(await readFile(join(stage.ledger, "data/expenses/2026.json")));
    assert.ok(entries.find((e) => e.id === summary["assertion-id"]).postings[0].assert);
    assert.ok((await readFile(join(stage.ledger, summary.source))).equals(buffer));
    await go("queue/?filed=2026-11-28&account=" + encodeURIComponent(config.account));
    await expect(
      page.getByRole("link", { name: "Open filed statement", exact: true }),
    ).toBeVisible();
    await expect(page.locator(".stored-statement")).toContainText("965");
    await snap("filed-statement-" + extension);
    record(
      "7A " +
        extension +
        " upload, detected reader/account, running balance checklist, Apply, membership, assertion, audit commit and filed view",
    );
  }
  await quiesce();
  await control("reset-workflows", {});
  if (applyOnly) return;
  await control("gate", { state: "ready" });
  const config = await control("agent-statement-scenario", { tag: `${engine}-${theme}-${width}` });
  const response = await fetch(base + "__test/agent-statement-file", { method: "POST" });
  assert.ok(response.ok);
  const buffer = Buffer.from(await response.arrayBuffer()),
    name = `Unmapped-${persona}-${engine}-${theme}-${width}.csv`;
  await go("add/");
  await page
    .getByLabel("Upload files", { exact: true })
    .setInputFiles({ name, mimeType: "text/csv", buffer });
  await expect(page.locator(".pending-upload")).toHaveCount(0);
  await expect(page.locator(".file-interpretation")).toContainText("Will be read by the agent");
  await page.getByLabel("Statement account", { exact: true }).selectOption(config.account);
  await expect(page.locator(".file-interpretation")).toContainText(
    "Source values · Printed totals will be checked.",
  );
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  await expect
    .poll(
      async () => (await get("statements")).sessions.find((s) => s.original_name === name)?.state,
      { timeout: 30000 },
    )
    .toBe("found");
  let session = (await get("statements")).sessions.find((s) => s.original_name === name);
  assert.equal(session.extraction, "agent");
  assert.equal(session.agent_verified, true);
  assert.ok(session.learning);
  await go("queue/?session=" + session.id);
  await expect(
    page.getByText("Read by the agent · source values and totals checked", { exact: true }),
  ).toBeVisible();
  await page.getByLabel("Save this column mapping for future statements", { exact: true }).check();
  await expect.poll(async () => (await get("statements/" + session.id)).learn_mapping).toBe(true);
  await page.getByRole("button", { name: "Review checklist", exact: true }).click();
  for (const { row } of session.plan.items.filter((i) => i.needs_user))
    await page
      .getByRole("combobox", { name: "Decision for " + row.description, exact: true })
      .selectOption("pending");
  await expect(page.getByRole("button", { name: "Review apply", exact: true })).toBeEnabled();
  // A statement's Queue row carries a real, styled state tag.
  const queueRow = page.locator(".draft-queue .draft-row").filter({ hasText: name });
  await expect(queueRow.locator(".draft-status")).toHaveText("Decisions");
  await expect(queueRow.locator(".draft-status")).toHaveClass(/state-question/);
  await overflow("7B cited agent statement");
  await snap("draft-agent-statement");
  await page.getByRole("button", { name: "Review apply", exact: true }).click();
  // Keep the Queue's list refresh behind the explicit Apply result. The old row
  // must leave Needs you even while focus holds the surrounding workspace.
  let releaseList;
  const listGate = new Promise((resolve) => (releaseList = resolve)),
    listReads = [];
  const listPattern = base + "api/statements";
  const holdList = (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const pending = guard(route, async () => {
      const response = await fetchRoute(route);
      await listGate;
      await (typeof response.status === "function" && response.status() === 304
        ? route.continue()
        : route.fulfill({ response }));
    });
    listReads.push(pending);
    return pending;
  };
  await page.route(listPattern, holdList);
  try {
    await page.getByRole("button", { name: "Apply statement", exact: true }).click();
    await expect
      .poll(async () => (await get("statements/" + session.id)).state, { timeout: 180000 })
      .toBe("applied");
    await expect(
      page.getByRole("heading", { name: "Statement applied", exact: true }),
    ).toBeVisible();
    // B-2 P15: the applied box keeps the reader box's hairline, not a heavier control border.
    const hairlines = await page.evaluate(() => {
      const applied = document.querySelector(".statement-applied"),
        probe = document.createElement("div");
      probe.style.borderTop = "1px solid var(--separator)";
      document.body.append(probe);
      const separator = getComputedStyle(probe).borderTopColor;
      probe.remove();
      return { applied: getComputedStyle(applied).borderTopColor, separator };
    });
    assert.equal(
      hairlines.applied,
      hairlines.separator,
      "Statement applied uses the separator hairline",
    );
    session = await get("statements/" + session.id);
    assert.ok(session.result.commit_id);
    const accounts = JSON.parse(await readFile(join(stage.ledger, "data/accounts.json"))).accounts;
    assert.equal(accounts[config.account].statement.reader, "generic-csv");
    const summary = JSON.parse(
      await readFile(join(stage.ledger, "data/card-statements.json")),
    ).find((s) => s.account === config.account);
    assert.equal(summary["closing-balance"], "92.00");
    assert.equal(summary.members.length, 2);
    assert.ok((await readFile(join(stage.ledger, summary.source))).equals(buffer));
    await expect(page.getByRole("dialog")).toHaveCount(0);
    const queueHeader = page.locator(".drafts-page .page-header");
    const subtitle = queueHeader.locator(".page-heading p");
    const viewport = page.viewportSize();
    const phone = width <= 760;
    const phoneHeaderHeights = async () => {
      if (!phone) return [];
      await page.setViewportSize({ ...viewport, width: 320 });
      const narrow = (await queueHeader.boundingBox()).height;
      await page.setViewportSize(viewport);
      return [narrow, (await queueHeader.boundingBox()).height];
    };
    // Exercise the wrap that wider system fonts can produce on phones.
    const widerSubtitle =
      phone &&
      (await page.addStyleTag({
        content: ".drafts-page .page-heading p { font-family: monospace; }",
      }));
    await expect(subtitle).toHaveText(/\d+ needs? your attention/);
    const headerBefore = await phoneHeaderHeights();
    // Applied, the statement leaves Needs you even while focus stays in its detail.
    const appliedLink = page
      .locator(".statement-applied")
      .getByRole("link", { name: "View stored reconciliation", exact: true });
    await appliedLink.focus();
    await expect(appliedLink).toBeFocused();
    const appliedBox = await appliedLink.boundingBox();
    await expect(queueRow).toHaveCount(0);
    releaseList();
    const completedLists = await Promise.all(listReads);
    assert.deepEqual(completedLists.filter(Boolean), [], "Held Queue list responses complete");
    await expect(subtitle).toHaveText("Expenses and statements the agent is helping with.");
    await page.evaluate(
      () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
    );
    await expect(queueRow).toHaveCount(0);
    await expect(appliedLink).toBeFocused();
    const currentBox = await appliedLink.boundingBox();
    assert.deepEqual(
      await phoneHeaderHeights(),
      headerBefore,
      "Queue header height at 320 and 412 px",
    );
    for (const key of ["x", "y"])
      assert.ok(
        Math.abs(appliedBox[key] - currentBox[key]) <= 2,
        "A late Queue list must not move the applied statement link",
      );
    record(
      "held Queue statement lists: Apply removes its own row while detail focus stays held; late reads keep the result, focus and link geometry",
    );
    if (widerSubtitle) await widerSubtitle.evaluate((style) => style.remove());
    await snap("applied-agent-statement");
  } finally {
    releaseList();
    await Promise.all(listReads);
    await page.unroute(listPattern, holdList);
  }
  await quiesce();
  await go("add/");
  await page
    .getByLabel("Upload files", { exact: true })
    .setInputFiles({ name: "Next-unmapped.csv", mimeType: "text/csv", buffer });
  await expect(page.locator(".file-interpretation")).toContainText("Read by the built-in reader");
  record(
    "7B unknown statement, cited fake reading, source and totals gate, checked Apply, optional learned mapping and built-in recognition",
  );
  for (const useAgent of [false, true]) {
    await quiesce();
    await control("reset-workflows", {});
    await control("gate", { state: "ready" });
    const early = await control("early-card-scenario", {
      tag: `${engine}-${theme}-${width}`,
      agent: useAgent,
    });
    const extension = useAgent ? "csv" : "pdf",
      name = `Early-${useAgent ? "agent" : "reader"}-${engine}-${theme}-${width}.${extension}`;
    await go("add/");
    await page.getByLabel("Upload files", { exact: true }).setInputFiles({
      name,
      mimeType: useAgent ? "text/csv" : "application/pdf",
      buffer: Buffer.from(early.content, "base64"),
    });
    await expect(page.locator(".pending-upload")).toHaveCount(0);
    if (useAgent) {
      await expect(page.locator(".file-interpretation")).toContainText("Will be read by the agent");
      await page.getByLabel("Statement account", { exact: true }).selectOption(early.account);
    }
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect
      .poll(
        async () => (await get("statements")).sessions.find((s) => s.original_name === name)?.state,
        { timeout: 30000 },
      )
      .toBe("found");
    let session = (await get("statements")).sessions.find((s) => s.original_name === name);
    assert.equal(session.statement.account, early.account);
    assert.deepEqual(
      session.plan.items.map((i) => i.row.date),
      ["2026-10-31", "2026-10-29"],
    );
    assert.ok(session.checks.every((c) => c.ok));
    assert.equal(session.extraction, useAgent ? "agent" : "parser");
    await go("queue/?session=" + session.id);
    await page.getByRole("button", { name: "Review checklist", exact: true }).click();
    for (const { row } of session.plan.items.filter((i) => i.needs_user))
      await page
        .getByRole("combobox", { name: "Decision for " + row.description, exact: true })
        .selectOption("pending");
    for (const day of ["2026-10-31", "2026-10-29"]) {
      const item = session.plan.items.find((i) => i.row.date === day),
        row = page.locator(`[data-serial="${item.row.serial}"]`);
      await row.locator(".statement-row-details > summary").click();
      await expect(row.locator(".statement-row-details")).toContainText(
        new Intl.DateTimeFormat(
          { asha: "en-IN", empty: "en-US", jordan: "en-US", sam: "en-GB" }[persona],
          { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" },
        ).format(new Date(day + "T00:00:00Z")),
      );
    }
    await expect(page.getByRole("button", { name: "Review apply", exact: true })).toBeEnabled();
    await overflow("7A2 early card dates");
    await snap(`early-card-${useAgent ? "agent" : "reader"}-checklist`);
    await page.getByRole("button", { name: "Review apply", exact: true }).click();
    await page.getByRole("button", { name: "Apply statement", exact: true }).click();
    await expect
      .poll(async () => (await get("statements/" + session.id)).state, { timeout: 180000 })
      .toBe("applied");
    session = await get("statements/" + session.id);
    assert.ok(session.result.commit_id);
    await go("queue/?filed=2026-11-28&account=" + encodeURIComponent(early.account));
    await expect(page.locator(".stored-statement .statement-row")).toHaveCount(2);
    await overflow("7A2 filed early card");
    await snap(`early-card-${useAgent ? "agent" : "reader"}-filed`);
    record(
      `7A2 ${useAgent ? "cited fake agent" : "built-in reader"} accepts early card dates, shows purchase dates, and applies filed membership`,
    );
  }
  await quiesce();
  await control("reset-workflows", {});
  await go("add/");
}
