import assert from "node:assert/strict";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { hold } from "./held.mjs";
import { apiGet, fixtureFile, waitDraft } from "./idle.mjs";

const TOO_LATE = "Too late to stop. It is being saved.";

/** Stop on an item the agent works on, and Queue items whose buttons stay where they are. */
export async function runQueueStop({
  page,
  base,
  engine,
  theme,
  width,
  persona,
  expect,
  control,
  go,
  refresh,
  overflow,
  snap,
  record,
  resetDrafts,
}) {
  const get = apiGet(base),
    tag = `stop-${engine}-${theme}-${width}`,
    detail = page.locator(".draft-detail"),
    rows = page.locator(".draft-queue"),
    button = (name) => page.getByRole("button", { name, exact: true }),
    // On the page, or in its dialog, which does not scroll with the page behind it.
    place = (locator) =>
      locator.evaluate((node) => {
        const { x, y } = node.getBoundingClientRect();
        return { x, y: y + (node.closest("[role=dialog]") ? 0 : scrollY) };
      }),
    unmoved = async (locator, before, what) => {
      const after = await place(locator);
      assert.ok(
        Math.abs(after.x - before.x) < 1 && Math.abs(after.y - before.y) < 1,
        `${what} moved the button: ${JSON.stringify({ before, after })}`,
      );
    },
    noBands = async (what) =>
      assert.deepEqual(
        await page
          .locator(
            ":is(.draft-detail-wrap, .just-added) :is(.action-feedback, .action-error-slot, .statement-apply-note)",
          )
          .evaluateAll((nodes) =>
            nodes
              .filter((n) => !n.textContent && n.getClientRects().length && n.offsetHeight > 0)
              .map((n) => n.className),
          ),
        [],
        `${what}: no empty band is reserved for a message`,
      ),
    // How long the page takes to answer the press, in its own clock.
    pressStop = (stop) =>
      stop.evaluate(async (node) => {
        const started = performance.now();
        node.focus();
        node.click();
        while (node.textContent !== "Stopping…") {
          if (performance.now() - started > 5000) throw Error("Stop never answered");
          await new Promise((done) => setTimeout(done, 5));
        }
        return performance.now() - started;
      }),
    submit = async (text) => {
      const send = (path, body) =>
        fetch(base + "api/" + path, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      const { id } = await (await send("drafts", { text })).json();
      assert.equal((await send(`drafts/${id}/save`, {})).status, 200);
      return id;
    };
  await control("gate", { state: "ready" });
  await resetDrafts({ persona, empty: true });
  await control("scenario", { mode: "question" });
  const { steps } = await control("agent-steps", { steps: [] });
  await control("agent-steps", { steps: [{ kind: "held" }, ...steps] });

  const id = await submit("Paper Kite Market, groceries yesterday"),
    stopPath = `${base}api/drafts/${id}/stop`;
  await waitDraft(expect, get, id, "working");
  await go("queue/?draft=" + id);
  const stop = detail.getByRole("button", { name: /^Stop/ });
  await expect(stop).toHaveText("Stop");
  await expect(button("Discard")).toHaveCount(0);
  await noBands("Working item");
  await overflow("Queue item with Stop");
  await snap("S-working");
  // The save won: the refusal shows at the button, which stays where it is.
  const at = await place(stop);
  expectInjectedHttp(page, stopPath, 409);
  await page.route(
    stopPath,
    (route) => route.fulfill({ status: 409, json: { detail: TOO_LATE } }),
    {
      times: 1,
    },
  );
  await stop.click();
  await expect(detail.getByRole("alert")).toHaveText(TOO_LATE);
  await expect(stop).toHaveText("Stop");
  await unmoved(stop, at, "A refused Stop");
  // The real Stop, its answer held: the page answers the press without waiting for it.
  const answer = await hold(page, stopPath, { method: "POST" });
  let waited;
  try {
    waited = await pressStop(stop);
    assert.ok(waited < 100, `Stop answered after ${waited} ms`);
    await expect(detail.getByRole("alert")).toHaveCount(0);
    await unmoved(stop, at, "Stop");
    await snap("S-stopping");
    await answer.ready;
  } finally {
    await answer.release();
  }
  await expect(detail).toContainText("You stopped the agent.");
  await expect(rows.locator(".draft-status")).toHaveText("Stopped");
  await expect(rows.locator(".draft-status")).not.toHaveClass(/state-failed/);
  await expect(detail.getByRole("heading", { level: 2 })).toBeFocused();
  for (const name of ["Discard", "Finish it yourself", "Retry"])
    await expect(button(name)).toBeEnabled();
  assert.equal((await get("drafts/" + id)).runs.at(-1).outcome, "stopped");
  await noBands("Stopped item");
  await page.mouse.move(1, 1);
  await snap("S-stopped");
  record(`Stop answers the press at once, keeps a refusal at the button and leaves Retry`);

  await button("Retry").click();
  await waitDraft(expect, get, id, "question");
  await refresh();
  const send = button("Send answer"),
    field = page.locator(".draft-question select");
  await expect(send).toBeEnabled();
  await noBands("Question");
  await snap("S-question");
  const home = await place(send);
  await send.click();
  await expect(field).toBeFocused();
  await expect(detail.getByRole("alert")).toHaveText("Choose an account first.");
  await unmoved(send, home, "Send answer without an answer");
  await snap("S-question-empty");
  await field.selectOption({ index: 1 });
  await expect(detail.getByRole("alert")).toHaveCount(0);
  await expect(detail).toContainText("Answer saved to Queue");
  await unmoved(send, home, "Choosing an answer");
  const chosen = await field.inputValue();
  await control("scenario", { mode: "ready" });
  // The answer is taken, and the list that shows the item working is still on its way.
  const list = await hold(page, base + "api/drafts?include_added=true&include_review=true", {
    accept: (body) => JSON.parse(body).drafts.find((d) => d.id === id)?.state !== "question",
  });
  try {
    await send.click();
    await list.ready;
    await expect(field).toHaveValue(chosen);
    await unmoved(send, home, "Send answer");
  } finally {
    await list.release();
  }
  await waitDraft(expect, get, id, "added");
  record(
    "Send answer says what is missing, and sending never blanks the field or moves the button",
  );

  const seeded = await resetDrafts({ persona: "asha" });
  await go("queue/?draft=" + seeded.ids[1]);
  await expect(button("Retry")).toBeVisible();
  await noBands("Failed item");
  await snap("S-failed");
  const receipt = await control("attachment-receipt-failed", {});
  await go("queue/?draft=" + receipt.id);
  await expect(button("Dismiss")).toBeVisible();
  await noBands("Receipt");
  await snap("S-receipt");
  record("Failed items and receipts reserve no empty bands");

  // A receipt read in the background shows its Stop beside the saved payment, on Add.
  await control("agent-steps", { steps: [{ kind: "held" }] });
  await button("Retry").click();
  await expect
    .poll(async () => (await get("drafts/" + receipt.id)).receipt_reading.state)
    .toBe("reading");
  await go("add/?draft=" + receipt.id);
  const added = page.locator(".just-added-row"),
    stopReceipt = added.getByRole("button", { name: /^Stop/ });
  await expect(stopReceipt).toHaveText("Stop");
  await snap("S-receipt-reading");
  await stopReceipt.click();
  await expect(added).toContainText("You stopped the agent.");
  for (const name of ["Retry", "Dismiss"])
    await expect(added.getByRole("button", { name, exact: true })).toBeEnabled();
  await noBands("Stopped receipt");
  await snap("S-receipt-stopped");
  await go("queue/");
  await expect(rows.locator(`[href$="draft=${receipt.id}"] .draft-status`)).toHaveText("Stopped");
  record("A background receipt stops beside its saved payment, which stays");

  await resetDrafts({ persona, empty: true });
  const config = await control("agent-statement-scenario", { tag }),
    { steps: reading } = await control("agent-steps", { steps: [{ kind: "held" }] });
  await control("agent-steps", { steps: [{ kind: "held" }, ...reading] });
  await go("add/");
  await page.getByLabel("Upload files", { exact: true }).setInputFiles({
    name: "Cedar-export.csv",
    mimeType: "text/csv",
    buffer: await fixtureFile(base, "agent-statement-file"),
  });
  await expect(page.locator(".pending-upload")).toHaveCount(0);
  await page.getByLabel("Statement account", { exact: true }).selectOption(config.account);
  await button("Continue").click();
  let session;
  await expect
    .poll(async () => (session = (await get("statements")).sessions[0])?.reading_run, {
      timeout: 30000,
    })
    .toBeTruthy();
  await go("queue/?session=" + session.id);
  const statement = page.locator(".statement-current"),
    stopReading = statement.getByRole("button", { name: /^Stop/ });
  await expect(stopReading).toHaveText("Stop");
  await noBands("Statement being read");
  await overflow("Statement with Stop");
  await snap("S-statement-reading");
  waited = await pressStop(stopReading);
  assert.ok(waited < 100, `Stop answered after ${waited} ms`);
  await expect(statement).toContainText("You stopped the agent");
  await expect(rows.locator(".draft-status")).toHaveText("Stopped");
  await expect(statement.getByRole("heading", { level: 2 })).toBeFocused();
  await noBands("Stopped statement");
  await page.mouse.move(1, 1);
  await snap("S-statement-stopped");
  await button("Retry").click();
  await expect(button("Review checklist")).toBeVisible({ timeout: 60000 });
  await button("Review checklist").click();
  await expect(button("Review apply")).toBeVisible();
  await noBands("Statement checklist");
  await snap("S-statement-checklist");
  record("A statement stops with its file kept, and Retry reads it");

  for (const { row } of (await get("statements/" + session.id)).plan.items)
    await page
      .getByRole("combobox", { name: "Decision for " + row.description, exact: true })
      .selectOption("pending");
  await expect(button("Review apply")).toBeEnabled();
  await button("Review apply").click();
  const apply = button("Apply statement"),
    dialog = page.getByRole("dialog"),
    applyAt = await place(apply);
  const applied = await hold(page, `${base}api/statements/${session.id}/apply`, { method: "POST" });
  try {
    await apply.click();
    await expect(dialog.locator(".action-feedback")).toContainText("Accepted.");
    await unmoved(apply, applyAt, "Apply statement");
    await snap("S-statement-applying");
    await applied.ready;
  } finally {
    await applied.release();
  }
  await expect(page.getByRole("heading", { name: "Statement applied" })).toBeVisible({
    timeout: 60000,
  });
  record("Apply shows its progress without moving its buttons");
  await resetDrafts({ persona, empty: true });
}
