// Revision-3 Add: production UI and routing, offline fakes and disposable ledgers.
import assert from "node:assert/strict";
import { runAddTiming, holdAddResponse } from "./add-timing.mjs";
import { runAddPolish } from "./add-polish.mjs";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
export async function runAdd({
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
}) {
  const get = async (path) => {
    const r = await fetch(base + "api/" + path);
    assert.ok(r.ok, await r.clone().text());
    return r.json();
  };
  const words = page.locator("#expense-words"),
    bar = page.locator(".add-savebar"),
    list = page.locator(".just-added"),
    understood = page.locator(".understood-panel"),
    button = page.getByRole("button", { name: "Continue", exact: true });
  const shots = (state) => snap("add-r3-" + state);
  const visit = async (results) => {
    const manifest = JSON.parse(await readFile(join(stage.ledger, "ledger.json"), "utf8"));
    await page.evaluate(
      ({ key, results }) => {
        sessionStorage.setItem(key, JSON.stringify(results));
        window.dispatchEvent(new Event("add-results-changed"));
      },
      { key: `ledger-add-visit-${manifest.id}`, results },
    );
    await refresh();
  };
  const position = async () => words.evaluate((node) => node.getBoundingClientRect().top);
  const geometry = async (label) =>
    console.log(
      "ADD_LAYOUT " +
        JSON.stringify({
          label,
          ...(await words.evaluate((node) => ({
            top: node.getBoundingClientRect().top,
            scrollY,
            body: document.body.scrollHeight,
            padding: getComputedStyle(document.documentElement).scrollPaddingBottom,
            bar: document.querySelector(".add-savebar").getBoundingClientRect().toJSON(),
            nav: document.querySelector(".phone-live-nav").getBoundingClientRect().toJSON(),
          }))),
        }),
    );
  const visibleAboveBar = async (locator) => {
    await expect(locator).toBeVisible();
    const b = await locator.boundingBox(),
      save = await bar.boundingBox();
    if (width < 760)
      assert.ok(
        b.y + b.height <= save.y + 1,
        `Action must be above save bar: ${JSON.stringify({ b, save, layout: await page.evaluate(() => ({ scrollY, height: document.documentElement.scrollHeight, feedback: [...document.querySelectorAll(".action-feedback")].map((node) => ({ height: node.getBoundingClientRect().height, y: node.getBoundingClientRect().y })), row: document.querySelector(".just-added-row")?.getBoundingClientRect().toJSON() })) })}`,
      );
  };
  await control("gate", { state: "ready" });
  await resetDrafts({ persona, empty: true });
  await go("add/");
  await expect(words).toBeEnabled();
  await expect(list).toHaveCount(0);
  if (width < 760) await expect(understood).toBeHidden();
  const top = await position();
  await shots("idle-" + persona);
  await page.getByRole("button", { name: "Examples", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "Examples" })).toContainText("statement for");
  await shots("examples");
  await page.getByRole("dialog").locator(".example-button").first().click();
  await expect(words).toBeFocused();
  await expect(words).not.toHaveValue("");
  await expect(button).toBeEnabled();
  await expect(bar.locator("strong")).toHaveText("Ready to continue");
  await shots("expense");
  if (width > 760) {
    const panels = await page.locator(".composer-panel,.understood-panel").evaluateAll((nodes) =>
      nodes.map((n) => {
        const r = n.getBoundingClientRect();
        return { top: r.top, height: r.height, bottom: r.bottom };
      }),
    );
    assert.ok(Math.abs(panels[0].top - panels[1].top) < 1);
    assert.ok(Math.abs(panels[0].height - panels[1].height) < 1);
    assert.ok(panels[0].height >= 320);
    assert.ok((await bar.boundingBox()).y >= panels[0].bottom - 1);
  }
  await words.fill("");
  await expect(list).toHaveCount(0);
  const seeded = await control("add-result", { state: "working", pending_question: true });
  await visit([seeded]);
  await expect(list).toContainText("Working");
  await shots("working");
  assert.equal(await position(), top);
  await geometry("before-next");
  await words.fill("Next meal 14 paid with cash");
  await geometry("after-fill");
  const caret = await words.evaluate((n) => n.selectionStart);
  await control("add-result", { id: seeded.id, state: "added" });
  await refresh();
  await expect(list).toContainText("Added");
  await expect(words).toHaveValue("Next meal 14 paid with cash");
  await expect(words).toBeFocused();
  assert.equal(await words.evaluate((n) => n.selectionStart), caret);
  await expect(page.locator("[aria-live=polite]").last()).toContainText("Added");
  await geometry("after-completion");
  assert.equal(await position(), top);
  await expect(button).toBeEnabled();
  await shots("typing-next");
  await words.fill("");
  await shots("added");
  const first = list.locator(".just-added-row").first();
  await expect(first.locator(".result-status")).toHaveText("Added");
  await expect(first.locator(".result-summary h3")).toContainText("Copper Finch meal · ");
  // Each capture waits for its own outcome. A Not an expense result shows its explanation and links nowhere: nothing entered the ledger or the Queue.
  for (const [state, name, extra, status] of [
    ["question", "needs-answer", {}, "Needs an answer"],
    ["failed", "failed", {}, "Failed"],
    ["added", "not-expense", { not_expense: true }, "Not an expense"],
  ]) {
    await control("add-result", { id: seeded.id, state, ...extra });
    await refresh();
    await expect(first.locator(".result-status")).toHaveText(status);
    if (name === "not-expense") {
      await expect(first).toContainText("This file is a note, with no payment.");
      await expect(first.getByRole("link")).toHaveCount(0);
      await expect(first.getByRole("button", { name: "More", exact: true })).toHaveCount(0);
      await expect(bar).toContainText("Not an expense");
    }
    await shots(name);
    assert.equal(await position(), top);
  }
  const many = [];
  for (let i = 0; i < 4; i++)
    many.unshift(
      await control("add-result", {
        state: i === 3 ? "question" : i === 2 ? "working" : "added",
        text: "Fictional result " + i,
      }),
    );
  await visit(many.slice(0, 3));
  await expect(page.locator(".just-added-row")).toHaveCount(3);
  assert.deepEqual(
    await page
      .locator(".just-added-row")
      .evaluateAll((nodes) => nodes.map((n) => n.dataset.resultId)),
    many.slice(0, 3).map((x) => x.id),
  );
  await shots("three-rows");
  await page.waitForLoadState("networkidle");
  await page.reload();
  await expect(page.locator(".just-added-row")).toHaveCount(3);
  record(
    "6e stable input top, late completion preserves words/focus/caret, polite announcements, examples, real result states and three-row visit recovery",
  );
  for (const [state, name] of [
    ["reading", "statement-reading"],
    ["found", "statement-decisions"],
    ["applied", "statement-applied"],
  ]) {
    const item = await control("add-statement-state", { state });
    await visit([item]);
    await expect(list).toContainText(
      state === "reading" ? "Reading" : state === "found" ? "Needs decisions" : "Applied",
    );
    await shots(name);
  }
  await quiesce();
  await control("reset-workflows", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  const seed = await control("rules", {});
  await go("add/");
  const feedback = page.locator(".add-page > .action-feedback");
  const slotHeight = (await feedback.boundingBox()).height;
  const usual = page.getByRole("complementary", { name: "Usual payment" });
  const paymentDate = usual.getByLabel("Payment date"),
    addUsual = usual.getByRole("button", { name: "Add as usual", exact: true });
  // Exercise the late-payment choice on a known date regardless of the day the suite runs.
  await words.fill("Birch rent 100 " + seed.currency);
  await paymentDate.fill("2026-11-12");
  await expect(usual.getByRole("group", { name: /Date from/ })).toBeVisible();
  await expect(addUsual).toBeDisabled();
  await usual.getByLabel("This payment only", { exact: true }).check();
  await expect(addUsual).toBeEnabled();
  await addUsual.click();
  await expect(words).toHaveValue("");
  await expect(words).toBeFocused();
  assert.equal(await position(), top, "The committed save restores the Add input position");
  let added;
  await expect
    .poll(
      async () => {
        added = (await get("drafts?include_added=true")).find((d) =>
          d.text.startsWith("Birch rent"),
        );
        return added?.state;
      },
      { timeout: 180000 },
    )
    .toBe("added");
  await refresh();
  const open = list.getByRole("link", { name: "Open entry", exact: true });
  await visibleAboveBar(open);
  await shots("rule");
  await list.getByRole("button", { name: "More", exact: true }).click();
  await visibleAboveBar(open);
  await expect(list.getByRole("button", { name: "Undo", exact: true })).toHaveCount(0);
  await shots("rule-more");
  await words.fill("Lunch 14 cash");
  await visibleAboveBar(open);
  await words.fill("");
  const clearedTop = await position();
  if (clearedTop !== top) await geometry("after-clearing-next-payment");
  assert.equal(clearedTop, top);
  assert.equal((await feedback.boundingBox()).height, slotHeight);
  record("Add as usual waits for a late payment date choice, then saves with This payment only");
  if (width < 760) {
    await words.evaluate((node) => {
      node.focus({ preventScroll: true });
      window.scrollTo({ top: 32, behavior: "instant" });
    });
    const scroll = () => page.evaluate(() => scrollY);
    assert.equal(await scroll(), 32);
    await words.fill("Fictional words while scrolled");
    assert.equal(await scroll(), 32, "Typing keeps the chosen scroll position");
    await words.fill("");
    assert.equal(await scroll(), 32, "Erasing keeps the chosen scroll position");
    record("Typing and clearing Add words keep the chosen scroll position");
  }
  // A tall phone screenshot stays inside its preview box instead of covering the controls below.
  await quiesce();
  await resetDrafts({ persona, empty: true });
  await go("add/");
  await words.fill("Fictional tall screenshot");
  const tall = Buffer.from(
    await page.evaluate(() => {
      const canvas = document.createElement("canvas");
      canvas.width = 400;
      canvas.height = 4000;
      const context = canvas.getContext("2d");
      context.fillStyle = "#3a7";
      context.fillRect(0, 0, 400, 4000);
      return canvas.toDataURL("image/png").split(",")[1];
    }),
    "base64",
  );
  await page
    .getByLabel("Upload files", { exact: true })
    .setInputFiles({ name: "Tall-screenshot.png", mimeType: "image/png", buffer: tall });
  await expect(page.locator(".pending-upload")).toHaveCount(0);
  const tallPreview = page.locator(".attachment-preview").filter({ has: page.locator("img") });
  await expect
    .poll(() =>
      tallPreview.locator("img").evaluate((image) => image.complete && image.naturalHeight > 0),
    )
    .toBe(true);
  const previewBox = await tallPreview.boundingBox(),
    imageBox = await tallPreview.locator("img").boundingBox();
  assert.ok(previewBox.height <= 56.5 && previewBox.width <= 48.5, JSON.stringify(previewBox));
  assert.ok(
    imageBox.y >= previewBox.y - 0.5 &&
      imageBox.y + imageBox.height <= previewBox.y + previewBox.height + 0.5,
    `The tall image stays inside its preview: ${JSON.stringify({ previewBox, imageBox })}`,
  );
  record("A tall image's preview stays inside its 48x56 box");
  // Both choices use the production correction transaction, with the filed receipt kept.
  for (const answer of ["keep", "use"]) {
    await quiesce();
    await control("reset-workflows", {});
    await resetDrafts({ persona, empty: true });
    await control("gate", { state: "ready" });
    const { rules, currency } = await control("rules", {});
    await control("receipt-answer", { amount: "120.00" });
    await go("add/");
    const paymentWords =
      process.env.BROWSER_LARGE === "1" ? "Birch rent 100 " + currency : "Birch rent";
    await words.fill(paymentWords);
    const receipt = Buffer.from(
      await (await fetch(base + "__test/receipt", { method: "POST" })).arrayBuffer(),
    );
    await page
      .getByLabel("Upload files", { exact: true })
      .setInputFiles({ name: "Fictional-receipt.png", mimeType: "image/png", buffer: receipt });
    await expect(page.locator(".pending-upload")).toHaveCount(0);
    await paymentDate.fill(rules.find((rule) => rule.description === "Birch rent").date);
    await addUsual.click();
    await expect
      .poll(
        async () => {
          added = (await get("drafts?include_added=true")).find((d) => d.text === paymentWords);
          return added?.receipt_reading?.state;
        },
        { timeout: 180000 },
      )
      .toBe("question");
    await refresh();
    const receiptRow = list.locator(".receipt-inline");
    await visibleAboveBar(receiptRow.getByRole("button", { name: "Use the receipt" }));
    await visibleAboveBar(receiptRow.getByRole("button", { name: "Keep the entry" }));
    await shots("receipt-question");
    await words.fill("Lunch 14 cash");
    await expect(understood).toBeVisible();
    // The phone now reserves three rows for the next entry's pieces. Reveal
    // the earlier receipt with normal page scrolling before using its actions.
    if (width < 760)
      await receiptRow.evaluate((node) =>
        node.scrollIntoView({ block: "center", behavior: "instant" }),
      );
    await visibleAboveBar(receiptRow.getByRole("button", { name: "Use the receipt" }));
    await visibleAboveBar(receiptRow.getByRole("button", { name: "Keep the entry" }));
    await receiptRow.getByRole("button", { name: "More" }).click();
    await visibleAboveBar(receiptRow.getByRole("button", { name: "Use the receipt" }));
    await visibleAboveBar(receiptRow.getByRole("button", { name: "Keep the entry" }));
    await expect(button).toBeEnabled();
    await page.mouse.move(1, 1);
    await shots("receipt-more");
    const choice = await holdAddResponse(
      page,
      base + "api/drafts/" + added.id + "/receipt-choice",
      "POST",
    );
    try {
      await receiptRow
        .getByRole("button", { name: answer === "keep" ? "Keep the entry" : "Use the receipt" })
        .click();
      await choice.ready;
      await words.fill("Lunch 16 cash");
      const target = page.getByRole("button", { name: "Upload", exact: true });
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
      await target.hover();
      const before = await target.boundingBox(),
        beforeLayout = await target.evaluate((n) => ({
          y: n.getBoundingClientRect().y,
          scrollY,
          height: document.documentElement.scrollHeight,
          content: document.querySelector(".just-added").getBoundingClientRect().height,
          inner: innerHeight,
          page: document.querySelector(".add-page").getBoundingClientRect().toJSON(),
          floor: document.querySelector(".add-page").style.minHeight,
        }));
      await choice.release();
      await expect
        .poll(async () => (await get("drafts/" + added.id)).receipt_reading.state, {
          timeout: 180000,
        })
        .toBe("done");
      await expect(receiptRow).toContainText(answer === "keep" ? "Entry kept" : "Receipt");
      await expect(words).toHaveValue("Lunch 16 cash");
      await expect(target).toBeEnabled();
      const after = await target.boundingBox();
      const afterLayout = await target.evaluate((n) => ({
        y: n.getBoundingClientRect().y,
        scrollY,
        height: document.documentElement.scrollHeight,
        content: document.querySelector(".just-added").getBoundingClientRect().height,
        inner: innerHeight,
        page: document.querySelector(".add-page").getBoundingClientRect().toJSON(),
        floor: document.querySelector(".add-page").style.minHeight,
      }));
      assert.equal(after.y, before.y, JSON.stringify({ beforeLayout, afterLayout }));
      assert.equal(after.x, before.x);
    } finally {
      await choice.release();
    }
  }
  record(
    "6e entry link stays visible with More open and both held receipt choices preserve newer words and Upload target above phone bar",
  );
  await quiesce();
  await control("reset-workflows", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  let config = await control("scenario", { mode: "question" });
  await go("add/");
  await words.fill("Question for this payment");
  await button.click();
  await expect(words).toBeFocused();
  await expect(words).toHaveValue("");
  await expect(list).toContainText("Needs an answer", { timeout: 180000 });
  // Words-only statement detection must keep Continue blocked until a file arrives.
  await words.fill("bank statement for October");
  await expect(understood).toContainText("Attach the statement file");
  await expect(button).toBeDisabled();
  const metadata = JSON.parse(await readFile(join(stage.ledger, "data/accounts.json"))).accounts,
    identifier = metadata[config.account].statement.identifier;
  const pdf = async (query) =>
    Buffer.from(
      await (
        await fetch(
          base +
            `__test/statement?currency=${config.currency}&foreign=${config.foreign}&identifier=${identifier}${query}`,
          { method: "POST" },
        )
      ).arrayBuffer(),
    );
  await page.getByLabel("Upload files", { exact: true }).setInputFiles({
    name: "Locked-statement.pdf",
    mimeType: "application/pdf",
    buffer: await pdf("&locked=true"),
  });
  await expect(page.getByLabel("File password")).toBeVisible();
  await shots("encrypted");
  await understood.getByRole("button", { name: "Use as receipt" }).click();
  await expect(understood).toContainText("Receipt ·");
  await expect(page.getByLabel("File password")).toBeVisible();
  await understood.getByRole("button", { name: "Use as statement" }).click();
  await expect(understood).toContainText("Will be read by the agent");
  await page.getByLabel("File password").fill("wrong");
  await expect(understood).toContainText("That password didn't open the file. Try again.");
  await expect(page.getByLabel("File password")).toHaveValue("wrong");
  await page.getByLabel("File password").fill("fictional-passphrase");
  await expect(button).toBeEnabled();
  await shots("encrypted-ready");
  await button.click();
  // Focus returns when Continue answers; reading a locked PDF took 4.5 s on a loaded 2-vCPU box.
  await expect(words).toBeFocused({ timeout: 30000 });
  await expect(list).toContainText("Locked-statement.pdf");
  await expect
    .poll(
      async () =>
        (await get("statements")).sessions.find((s) => s.original_name === "Locked-statement.pdf")
          ?.state,
      { timeout: 30000 },
    )
    .toBe("found");
  await refresh();
  await expect(
    list
      .locator(".just-added-row")
      .filter({ hasText: "Locked-statement.pdf" })
      .locator(".result-status"),
  ).toHaveText("Needs decisions");
  await shots("statement-decisions");
  await page.getByLabel("Upload files", { exact: true }).setInputFiles({
    name: "Failed-check.pdf",
    mimeType: "application/pdf",
    buffer: await pdf("&bad=true"),
  });
  await expect(page.locator(".pending-upload")).toHaveCount(0);
  await button.click();
  await expect
    .poll(
      async () =>
        (await get("statements")).sessions.find((s) => s.original_name === "Failed-check.pdf")
          ?.state,
      { timeout: 30000 },
    )
    .toBe("couldnt_read");
  await refresh();
  await expect(list).toContainText("The printed totals don't add up, so nothing was saved");
  await expect(list.getByRole("button", { name: "Retry reading" })).toBeVisible();
  record(
    "6e words-only detection, shared PDF intake, wrong/right password retention, checked failure and retry with file retained",
  );

  // An unfamiliar PDF starts as a receipt and can still be explicitly routed.
  const blank = Buffer.from(
    await (await fetch(base + "__test/blank-pdf", { method: "POST" })).arrayBuffer(),
  );
  await page
    .getByLabel("Upload files", { exact: true })
    .setInputFiles({ name: "Unfamiliar.pdf", mimeType: "application/pdf", buffer: blank });
  await expect(understood).toContainText("Receipt ·");
  await expect(understood.getByRole("button", { name: "Use as statement" })).toBeVisible();
  await expect(button).toBeEnabled();
  await words.fill("October statement");
  await expect(understood).toContainText("Is this a statement or a receipt?");
  await expect(button).toBeDisabled();
  await expect(bar.locator("strong")).toHaveText("Choose statement or receipt");
  await expect(understood.locator(".panel-header .tag")).toHaveText("Statement or receipt?");
  await shots("ambiguous");
  await understood.getByRole("button", { name: "Statement", exact: true }).click();
  await expect(understood).toContainText("Will be read by the agent");
  await shots("ambiguous-statement");
  await understood.getByRole("button", { name: "Use as receipt" }).click();
  await expect(understood).toContainText("Receipt ·");
  await shots("ambiguous-receipt");
  await page.getByRole("button", { name: "Remove Unfamiliar.pdf" }).click();
  await words.fill("");
  await control("gate", { state: "signed out" });
  await refresh();
  await expect(page.locator(".add-blocking-notice")).toContainText(
    "Statements read by the built-in reader still work",
  );
  await shots("signedout");
  await page
    .getByLabel("Upload files", { exact: true })
    .setInputFiles({ name: "Builtin.pdf", mimeType: "application/pdf", buffer: await pdf("") });
  await expect(understood).toContainText("Read by the built-in reader");
  await expect(button).toBeEnabled();
  await shots("signedout-builtin");
  await button.click();
  await expect
    .poll(
      async () =>
        (await get("statements")).sessions.find((s) => s.original_name === "Builtin.pdf")?.state,
      { timeout: 30000 },
    )
    .toBe("found");
  await control("gate", { state: "ready" });
  await control("add-pause", { enabled: true });
  await refresh();
  await expect(page.locator(".add-blocking-notice")).toContainText("Resumes at");
  await shots("paused");
  await control("add-pause", { enabled: false });
  await refresh();
  const health = "**/api/health";
  await page.route(health, (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: '{"ok":false}' }),
  );
  await refresh();
  await expect(page.locator(".add-blocking-notice")).toContainText("You’re offline");
  assert.ok(
    (await page.locator(".add-blocking-notice").boundingBox()).y < (await words.boundingBox()).y,
  );
  await shots("offline");
  await page.unroute(health);
  await refresh();
  record(
    "6e ambiguous PDF choices, notices above input, paused resume time and signed-out built-in statement submission",
  );
  await quiesce();
  await control("reset-workflows", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  config = await control("scenario", { mode: "ready", attachment: "Fictional-receipt" });
  await control("reader-scenario", {
    extension: "csv",
    tag: "multi-" + engine + "-" + theme + "-" + width,
  });
  await go("add/");
  await words.fill("Lunch 18.60 with receipt");
  const csv = Buffer.from(
      await (
        await fetch(base + "__test/reader-file?extension=csv", { method: "POST" })
      ).arrayBuffer(),
    ),
    receipt = Buffer.from(
      await (await fetch(base + "__test/receipt", { method: "POST" })).arrayBuffer(),
    );
  await page.getByLabel("Upload files", { exact: true }).setInputFiles([
    { name: "Statement.csv", mimeType: "text/csv", buffer: csv },
    { name: "Unreadable.csv", mimeType: "text/csv", buffer: Buffer.from("Unmapped\nwrong\n") },
    { name: "Fictional-receipt.png", mimeType: "image/png", buffer: receipt },
  ]);
  await expect(page.locator(".pending-upload")).toHaveCount(0);
  await expect(page.locator(".file-interpretation")).toHaveCount(3);
  await shots("multi-files");
  await button.click();
  await expect
    .poll(
      async () =>
        (await get("statements")).sessions.find((s) => s.original_name === "Unreadable.csv")?.state,
      { timeout: 30000 },
    )
    .toBe("couldnt_read");
  await expect
    .poll(
      async () =>
        (await get("statements")).sessions.find((s) => s.original_name === "Statement.csv")?.state,
      { timeout: 30000 },
    )
    .toBe("found");
  await expect
    .poll(
      async () =>
        (await get("drafts?include_added=true")).find((d) => d.text === "Lunch 18.60 with receipt")
          ?.state,
      { timeout: 180000 },
    )
    .toBe("added");
  await refresh();
  await expect(page.locator(".just-added-row")).toHaveCount(3);
  record(
    "6e several files produce separate statement and receipt-expense drafts while a failed read leaves the others running",
  );
  await runAddTiming({
    page,
    base,
    stage,
    persona,
    expect,
    control,
    go,
    refresh,
    record,
    quiesce,
    resetDrafts,
  });
  await runAddPolish({
    page,
    base,
    persona,
    expect,
    control,
    go,
    snap,
    record,
    quiesce,
    resetDrafts,
  });
  await overflow("6e Add");
  await quiesce();
  await control("reset-workflows", {});
  await resetDrafts({ persona, empty: true });
}
