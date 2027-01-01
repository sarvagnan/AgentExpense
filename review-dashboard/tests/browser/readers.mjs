import { fixtureFile, foundStatement, apiGet } from "./idle.mjs";
// Production intake, readers, checklist and verified Apply; only fictional files.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";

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
  const get = apiGet(base);
  const waitApplied = async (id) => {
    let result;
    await expect
      .poll(async () => (result = await get("statements/" + id)).state, { timeout: 180000 })
      .toBe("applied");
    return result;
  };
  for (const extension of ["csv", "xlsx", "xls"]) {
    await quiesce();
    await control("reset-workflows", {});
    const config = await control("reader-scenario", {
      extension,
      tag: `${engine}-${theme}-${width}`,
      matching: true,
      pending_match: extension === "csv",
    });
    const name = `Fictional-${persona}-${engine}-${theme}-${width}.${extension}`;
    const buffer = await fixtureFile(base, "reader-file?extension=" + extension);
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
    if (extension === "csv") {
      // Words without an amount are about the file. With one they are an expense of their own.
      const words = page.locator("#expense-words"),
        understood = page.locator(".understood-body");
      await words.fill("Fern lunch 12");
      await expect(understood).toContainText("Your words become a separate expense.");
      await words.fill("The new export");
      await expect(understood).toContainText("Your words only describe the statement.");
      await expect(understood.getByRole("group", { name: "Expense details" })).toHaveCount(0);
      await overflow("words beside a statement");
      await snap("add-statement-words");
    }
    const next = page.getByRole("button", { name: "Continue", exact: true });
    const ready = await next.boundingBox();
    await next.click();
    await expect(page.locator(".file-interpretation")).toHaveCount(0);
    const { y } = await next.boundingBox();
    assert.ok(Math.abs(y - ready.y) < 1, `Continue stays put as reading starts: ${ready.y} ${y}`);
    let session = await foundStatement(expect, get, name, 30000);
    assert.deepEqual(await get("drafts?include_added=true"), []);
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
    if (extension === "csv") {
      // Another save makes the open checklist out of date. The page reads it again by itself.
      await control("unrelated-change", {});
      await expect(page.locator(".statement-replanned")).toContainText(
        "Your earlier choices are kept.",
      );
      await expect(matchChoice).toHaveValue(`match:${delayed.candidates[0].entryId}`);
      await expect(page.getByRole("button", { name: "Review apply", exact: true })).toBeEnabled();
    }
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
    session = await waitApplied(session.id);
    assert.equal(session.result.added, 1);
    assert.equal(session.result.changed, 2);
    assert.ok(session.result.commit_id);
    if (extension === "csv") {
      const [confirmed] = session.result.confirmed;
      assert.equal(confirmed.id, automatic.entry_id);
      const link = page.getByRole("link", { name: confirmed.description, exact: true });
      await expect(link).toHaveAttribute("href", new RegExp(`[?&]entry=${confirmed.id}(?:&|$)`));
      await link.click();
      await expect(page.locator("#transaction-inspector")).toContainText(confirmed.description);
    }
    const summary = (await stage.json("data/card-statements.json")).find(
      (s) => s.account === config.account,
    );
    assert.equal(summary.kind, "bank");
    assert.equal(summary["closing-balance"], "965.00");
    assert.equal(summary.members.length, 4);
    assert.equal(session.result.skipped, 1);
    assert.equal(summary.members[0].disposition, "pre-start");
    const entries = await stage.json("data/expenses/2026.json");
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
  await control("gate", { state: "ready" });
  const config = await control("agent-statement-scenario", { tag: `${engine}-${theme}-${width}` });
  const buffer = await fixtureFile(base, "agent-statement-file"),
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
  let session = await foundStatement(expect, get, name, 30000);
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
  await page.getByRole("button", { name: "Apply statement", exact: true }).click();
  session = await waitApplied(session.id);
  await expect(page.getByRole("heading", { name: "Statement applied", exact: true })).toBeVisible();
  // the applied box keeps the reader box's hairline, not a heavier control border.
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
  assert.ok(session.result.commit_id);
  const accounts = (await stage.json("data/accounts.json")).accounts;
  assert.equal(accounts[config.account].statement.reader, "generic-csv");
  const summary = (await stage.json("data/card-statements.json")).find(
    (s) => s.account === config.account,
  );
  assert.equal(summary["closing-balance"], "92.00");
  assert.equal(summary.members.length, 2);
  assert.ok((await readFile(join(stage.ledger, summary.source))).equals(buffer));
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await snap("applied-agent-statement");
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
    let earlySession = await foundStatement(expect, get, name, 30000);
    assert.equal(earlySession.statement.account, early.account);
    assert.deepEqual(
      earlySession.plan.items.map((i) => i.row.date),
      ["2026-10-31", "2026-10-29"],
    );
    assert.ok(earlySession.checks.every((c) => c.ok));
    assert.equal(earlySession.extraction, useAgent ? "agent" : "parser");
    await go("queue/?session=" + earlySession.id);
    await page.getByRole("button", { name: "Review checklist", exact: true }).click();
    for (const { row } of earlySession.plan.items.filter((i) => i.needs_user))
      await page
        .getByRole("combobox", { name: "Decision for " + row.description, exact: true })
        .selectOption("pending");
    for (const day of ["2026-10-31", "2026-10-29"]) {
      const item = earlySession.plan.items.find((i) => i.row.date === day),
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
    earlySession = await waitApplied(earlySession.id);
    assert.ok(earlySession.result.commit_id);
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
