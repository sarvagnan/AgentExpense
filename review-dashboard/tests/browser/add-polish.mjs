import assert from "node:assert/strict";
import { holdAddResponse, stable } from "./add-timing.mjs";
import { hold } from "./held.mjs";

export async function runAddPolish({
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
}) {
  await quiesce();
  await control("reset-workflows", {});
  await resetDrafts({ persona, empty: true });
  await control("gate", { state: "ready" });
  await control("confirmed-balances", {});
  await go("add/");
  const words = page.locator("#expense-words"),
    guess = page.getByRole("complementary", { name: "Usual payment" }),
    notice = page.getByRole("alert", { name: "Confirmed balance refusal" });
  const viewport = page.viewportSize();
  const understood = page.locator(".understood-panel");
  const upload = page.getByRole("button", { name: "Upload", exact: true });
  const next = page.getByRole("button", { name: "Continue", exact: true });
  for (const width of viewport.width < 760 ? [320, viewport.width] : [viewport.width]) {
    await page.setViewportSize({ ...viewport, width });
    await words.fill("Lunch 12 cash");
    await expect(next).toBeEnabled();
    const before = await understood.boundingBox();
    const uploadBefore = await upload.boundingBox();
    const reading = await holdAddResponse(page, "**/api/add/interpret", "POST");
    try {
      const text =
        "Lunch with friends at the little café beside the old bookshop 12 cash on 2 November";
      await words.fill(text);
      await reading.ready;
      await expect(understood.locator(".sentence-piece").first()).toContainText(
        /lunch|little café/i,
      );
      const lastPiece = understood.locator(".sentence-piece").last();
      assert.ok(
        await lastPiece.evaluate((piece) => {
          const sentence = piece.parentElement;
          return (
            sentence.scrollTop === 0 &&
            piece.getBoundingClientRect().bottom <= sentence.getBoundingClientRect().bottom + 1
          );
        }),
        `The last piece fits without scrolling at ${width}px`,
      );
      await stable(understood, before, expect);
      await stable(upload, uploadBefore, expect);
      await reading.release();
      await expect(next).toBeEnabled();
      await expect(words).toHaveValue(text);
      await expect(words).toBeFocused();
      await stable(understood, before, expect);
      await stable(upload, uploadBefore, expect);
      record(
        `Understood as stays ${before.height}px tall while expense hints update at ${width}px`,
      );
    } finally {
      await reading.release();
    }
  }
  await page.setViewportSize(viewport);
  await words.fill("Tutoring statement");
  const pdf = await fetch(base + "__test/blank-pdf", { method: "POST" });
  await page.getByLabel("Upload files", { exact: true }).setInputFiles({
    name: "Tutoring.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from(await pdf.arrayBuffer()),
  });
  const question = "Is this a statement or a receipt?";
  await expect(understood).toContainText(question);
  await guess.getByRole("button", { name: "Show usual payment" }).click();
  await expect(understood).toContainText(question);
  const checking = await holdAddResponse(page, "**/api/drafts/*/interpret", "POST");
  try {
    await words.fill("Cedar tutoring 100 statement on 30 October");
    await checking.ready;
    await expect(understood).toContainText(question);
    await expect(guess.getByRole("button", { name: "Add as usual" })).toBeDisabled();
  } finally {
    await checking.release();
  }
  await guess.getByLabel("Payment date").fill("2026-10-30");
  await guess.getByRole("checkbox", { name: /Add another anyway/ }).check();
  const addUsual = guess.getByRole("button", { name: "Add as usual" });
  await addUsual.evaluate((button, question) => {
    button.addEventListener(
      "click",
      () => {
        const start = performance.now();
        const observer = new MutationObserver(() => {
          if (document.querySelector(".understood-panel")?.textContent.includes(question)) return;
          performance.measure("usual-pdf-answer", { start });
          observer.disconnect();
        });
        observer.observe(document.querySelector(".understood-panel"), {
          characterData: true,
          childList: true,
          subtree: true,
        });
      },
      { capture: true, once: true },
    );
  }, question);
  const saving = await holdAddResponse(page, "**/api/drafts/*/usual", "POST");
  const request = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/usual"));
  try {
    await addUsual.click();
    await expect(understood).not.toContainText(question);
    await expect(understood.getByRole("button", { name: "Use as statement" })).toBeVisible();
    await saving.ready;
    assert.deepEqual(Object.values((await request).postDataJSON().file_kinds), ["receipt"]);
  } finally {
    await saving.release();
  }
  await expect(notice).toBeVisible();
  await expect(understood).not.toContainText(question);
  // Informational: the held-response assertions above already prove the question clears first.
  const elapsed = await page.evaluate(
    () => performance.getEntriesByName("usual-pdf-answer").at(-1)?.duration,
  );
  record(
    elapsed === undefined
      ? "Adding as usual clears the PDF question before the response (time not measured)"
      : `Adding as usual clears the PDF question in ${elapsed.toFixed(1)}ms before the response`,
  );
  const spacing = await notice.evaluate((node) => {
    const facts = node.querySelector(".facts").getBoundingClientRect(),
      heading = node.querySelector("section h3").getBoundingClientRect();
    return {
      gap: heading.top - facts.bottom,
      expected: parseFloat(
        getComputedStyle(document.documentElement).getPropertyValue("--space-4"),
      ),
    };
  });
  assert.ok(
    spacing.gap >= spacing.expected,
    `Possible duplicates needs the section spacing token: ${JSON.stringify(spacing)}`,
  );
  await expect(notice.locator(":scope > div > p").first()).toHaveText(/^The /);
  await expect(page.locator(".add-savebar .live-error")).toHaveCount(0);
  await snap("add-polish-refusal");
  await notice.getByRole("button", { name: "Discard", exact: true }).click();
  await expect(words).toHaveValue("");
  await words.fill("Lunch on 2026-11-02");
  const date = page.getByTitle("Date · You typed it", { exact: true });
  const expected = await page.evaluate(
    (locale) =>
      new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", year: "numeric" }).format(
        new Date(2026, 10, 2, 12),
      ),
    { asha: "en-IN", empty: "en-US", jordan: "en-US", sam: "en-GB" }[persona],
  );
  await expect(date).toHaveText(expected);
  await date.click();
  await page.getByRole("dialog").getByLabel("Date", { exact: true }).fill("2026-11-03");
  await page.getByRole("button", { name: "Use this", exact: true }).click();
  await expect(date).not.toContainText("2026-11-03");
  await snap("add-polish-date");
  record(
    "Add polish: duplicate section spacing, capital source, notice without duplicate save error, localized typed and edited date chips",
  );
  await words.fill("Read my card statement");
  const blank = await fetch(base + "__test/blank-pdf", { method: "POST" });
  await page.getByLabel("Upload files", { exact: true }).setInputFiles({
    name: "Statement.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from(await blank.arrayBuffer()),
  });
  await expect(understood).toContainText("Will be read by the agent");
  await expect(understood).not.toContainText("Checking the file…");
  const before = await understood.boundingBox();
  const uploadBefore = await upload.boundingBox();
  const ruleRequests = [];
  const rules = (r) => {
    if (/\/api\/rules(?:[/?]|$)/.test(r.url())) ruleRequests.push(r.url());
  };
  page.on("request", rules);
  const reading = await hold(page, "**/api/drafts/*/interpret", {
    method: "POST",
    transform: () => "Invalid JSON",
  });
  try {
    const text = "Read my card statement for May";
    await words.fill(text);
    await reading.ready;
    await expect(understood).toContainText("Checking the file…");
    await stable(understood, before, expect);
    await stable(upload, uploadBefore, expect);
    await reading.release();
    await expect(understood.locator(".file-check-status .live-error")).toBeVisible();
    await expect(understood).toContainText("Will be read by the agent");
    await stable(understood, before, expect);
    await stable(upload, uploadBefore, expect);
    await expect(words).toHaveValue(text);
    assert.deepEqual(ruleRequests, []);
    record("Held file interpretation and error preserve geometry and start no Rules calls");
  } finally {
    await reading.release();
    page.off("request", rules);
  }
  await words.fill("Lunch 12 cash");
  await understood.getByRole("button", { name: "Use as statement" }).click();
  await expect(next).toBeEnabled();
  const expense = understood.getByRole("group", { name: "Expense details" });
  await expect(expense).toBeVisible();
  const mixed = await understood.boundingBox();
  const mixedReading = await holdAddResponse(page, "**/api/drafts/*/interpret", "POST");
  try {
    await words.fill("Lunch 14 cash");
    await mixedReading.ready;
    await expect(expense).toBeVisible();
    await stable(understood, mixed, expect);
    await mixedReading.release();
    await expect(next).toBeEnabled();
    await expect(expense).toBeVisible();
    await stable(understood, mixed, expect);
    record("Held statement recognition keeps the independent expense sentence visible");
  } finally {
    await mixedReading.release();
  }
  // Discard releases the composer immediately. Wait for its checked write
  // before resetting the fixture, even when the ledger worker is busy.
  await expect(
    page.locator(
      '.pending-removal:is([data-action-state="queued"], [data-action-state="saving"], [data-action-state="waiting"])',
    ),
  ).toHaveCount(0, { timeout: 30000 });
  await quiesce();
  await control("reset-workflows", {});
  await resetDrafts({ persona, empty: true });
}
