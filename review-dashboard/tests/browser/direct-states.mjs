import { assertOwnAlertsClear } from "./action-alerts.mjs";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { coveredAction, committedOutcome } from "./action-coverage.mjs";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { hold as holdResult, forward, guard, gone } from "./held.mjs";
import { holdWrite } from "./immediate-actions.mjs";

const explicitContinuations = new Set([
  "delete",
  "delete-before-removal",
  "trash-removal",
  "empty-trash",
  "queue-discard",
  "statement-discard",
  "suggestion-confirm",
  "suggestion-dismiss",
  "bill",
  "receipt-use",
  "receipt-keep",
  "statement-apply",
  "review-separate",
  "review-merge",
  "review-import",
  "setup-import",
  "account-create",
]);
const sidebarOnly = new Set(["restore", "queue-restore", "statement-restore"]);
export function directAction({ page, base, expect, snap = async () => {}, record = () => {} }) {
  return async function action(
    name,
    button,
    pattern,
    {
      input = null,
      container = null,
      method = "POST",
      other = null,
      closeAfter = true,
      onPending = null,
      onFailed = null,
      beforeRetry = null,
      onRetryPending = null,
      beforeSavedCheck = null,
      afterSavedCheck = null,
      requireAcknowledgement = false,
      allowContinuation = explicitContinuations.has(name),
    } = {},
  ) {
    const paints = () =>
      page.evaluate(
        () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
      );
    const dialogNotice = async () => {
      const result = await page.evaluate(() => {
        const notice = document.querySelector(".data-refresh-notice"),
          layer = document.querySelector(".dialog-layer");
        if (!notice || !layer || !notice.getClientRects().length) return null;
        const a = notice.getBoundingClientRect(),
          b = layer.querySelector(".dialog").getBoundingClientRect();
        return {
          overlap: a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top,
          notice: Number(getComputedStyle(notice).zIndex),
          dialog: Number(getComputedStyle(layer).zIndex),
        };
      });
      if (result?.overlap)
        assert.ok(
          result.notice < result.dialog,
          "A background publication banner must stay behind the open dialog",
        );
    };
    const heading =
      container && (await container.locator("h1,h2,h3").count())
        ? container.locator("h1,h2,h3").first()
        : page.locator(".content h1").first();
    const originalContainer = container ? await container.elementHandle() : null;
    const alertOwner = await button.evaluateHandle(
      (node, name) =>
        name === "account-create"
          ? node.closest(".statement-currency")
          : node.closest(".dialog") ||
            node.closest('.receipt-inline,[aria-label="Receipt reading"]') ||
            (/^(rule-|suggestion-)/.test(name) || ["new-rule", "remove-bill"].includes(name)
              ? node.closest(".rules-page")
              : null) ||
            node.closest("form,.draft-detail,.setup-content,article,.content"),
      name,
    );
    const controls = [input, button, heading],
      handles = await Promise.all(controls.map((node) => (node ? node.elementHandle() : null)));
    const boxes = async () =>
      Promise.all(
        handles.map((node) =>
          node
            ? node.evaluate((node) => {
                if (!node.isConnected) return null;
                const box = node.getBoundingClientRect();
                return { x: box.x, y: box.y, width: box.width, height: box.height };
              })
            : null,
        ),
      );
    const check = (before, after, phase) =>
      before.forEach((box, index) => {
        if (!box) return;
        if (!after[index]) {
          assert.ok(
            allowContinuation && phase === "saved",
            name + " unexpectedly removed a control",
          );
          return;
        }
        for (const key of ["x", "y"])
          assert.ok(
            Math.abs(box[key] - after[index][key]) <= 2,
            `${name} ${phase} control ${index} moved at ${key}: ${box[key]} → ${after[index][key]}`,
          );
      });
    await page.evaluate(() => {
      window.__directCompleted ??= [];
      if (!window.__directListening) {
        window.__directListening = true;
        window.addEventListener("direct-write-saved", (event) =>
          window.__directCompleted.push(event.detail),
        );
      }
    });
    const failure = await holdWrite(page, pattern, { fail: true, method, name });
    let value,
      before,
      inputFocused = false;
    try {
      await button.click();
      const original = await failure.ready,
        path = original.url().slice((base + "api/").length);
      const state = page
        .locator("[data-action-path]")
        .filter({ has: page.locator('[role="status"]') });
      await page.waitForFunction(
        (path) =>
          Array.from(document.querySelectorAll("[data-action-path]")).some(
            (node) =>
              node.dataset.actionPath === path &&
              ["saving", "queued"].includes(node.dataset.actionState) &&
              node.getClientRects().length &&
              getComputedStyle(node).visibility !== "hidden",
          ),
        path,
      );
      await onPending?.();
      if (input) {
        value = await input.inputValue();
        if (await input.isEditable()) {
          await input.scrollIntoViewIfNeeded();
          await input.focus();
          inputFocused = true;
        }
      }
      if (!other) {
        if (input && (await input.isEditable())) other = input;
        else if (
          container &&
          (await container
            .getByRole("button", { name: /^(Cancel|Back to checklist|Close)$/ })
            .count())
        )
          other = container
            .getByRole("button", { name: /^(Cancel|Back to checklist|Close)$/ })
            .first();
        else if (name.startsWith("rule-") || name === "remove-bill")
          other = page.getByRole("button", { name: "Refresh rules", exact: true });
        else if (name === "bill") other = page.getByLabel("Pay by (optional)", { exact: true });
        else if (name === "account-approval") other = page.locator(".answer-differently summary");
        else if (name === "account-create")
          other = page.getByRole("button", { name: "Discard", exact: true });
        else if (name === "queue-discard" || name === "statement-discard")
          other = page
            .locator(".draft-toolbar")
            .getByRole("button", { name: "Refresh", exact: true });
        else if (name === "review-separate")
          other = page.getByRole("button", { name: "Export decisions", exact: true });
        else if (sidebarOnly.has(name))
          other = page.locator('nav a[href$="queue/"]').filter({ visible: true }).first();
        else throw Error(name + " must name its relevant usable control");
      }
      await expect(other).toBeEnabled();
      if (await other.evaluate((node) => node.matches("button,a")))
        await other.click({ trial: true });
      await other.focus();
      const usable = await other.evaluate(
        (node) =>
          node.getAttribute("aria-label") ||
          node.labels?.[0]?.textContent?.trim() ||
          node
            .getAttribute("aria-labelledby")
            ?.split(/\s+/)
            .map((id) => document.getElementById(id)?.textContent?.trim())
            .join(" ") ||
          node.textContent?.trim() ||
          node.id,
      );
      assert.ok(usable, "Name the relevant usable control");
      await page.evaluate(() => (window.__actionFocus = document.activeElement));
      await paints();
      before = await boxes();
      await dialogNotice();
      await snap("immediate-" + name + "-pending");
      await failure.release();
      const feedback =
        container && (await container.getAttribute("role")) === "dialog" ? container : page;
      const failed = feedback
        .locator('.action-feedback [data-action-state="failed"]:visible')
        .last();
      await expect(failed).toContainText("Your words are kept");
      const retry = failed.getByRole("button", { name: "Retry", exact: true });
      await expect(retry).toBeEnabled();
      await paints();
      await onFailed?.();
      await snap("immediate-" + name + "-failed");
      check(before, await boxes(), "failed");
      assert.equal(
        await page.evaluate(() => document.activeElement === window.__actionFocus),
        true,
        name + " failure moved focus",
      );
      if (input) {
        await expect(input).toHaveValue(value);
        if (inputFocused) await expect(input).toBeFocused();
      }
      const success = await holdWrite(page, pattern, { method, name: `${name} Retry` });
      let accepted,
        workerResult,
        claimRequests = 0,
        observeClaim;
      if (name === "hand-add")
        workerResult = await holdResult(page, base + "api/" + path.replace(/\/hand-add$/, ""), {
          accept: (body) => JSON.parse(body).state === "added",
        });
      try {
        if (name === "usual-payment" && page.viewportSize()?.width <= 760) {
          const position = await retry.evaluate((node) => {
            node.scrollIntoView({ block: "end", behavior: "instant" });
            const { top, bottom } = node.getBoundingClientRect();
            const limit = Math.min(
              innerHeight,
              ...Array.from(
                document.querySelectorAll(".add-savebar,.phone-live-nav"),
                (bar) => bar.getBoundingClientRect().top,
              ),
            );
            return { top, bottom, limit };
          });
          assert.ok(
            position.top >= 0 && position.bottom <= position.limit,
            `Usual-payment Retry scrolls clear of the phone bars ${JSON.stringify(position)}`,
          );
          record("Usual-payment Retry scrolls clear of the fixed phone bars after a failed write");
        }
        await beforeRetry?.();
        await retry.click();
        accepted = await success.ready;
        if (name === "hand-add")
          assert.equal(
            accepted.postData(),
            original.postData(),
            "Hand Retry sends the exact failed-before-server body",
          );
        const savedPath = accepted.url().slice((base + "api/").length),
          savedBody = accepted.postData() || "";
        if (workerResult) {
          const sourceUrl = base + "api/" + savedPath.replace(/\/hand-add$/, "");
          observeClaim = (request) => {
            if (request.url() === sourceUrl + "/claim") claimRequests++;
          };
          page.on("request", observeClaim);
          await page.route(
            sourceUrl,
            async (route) => {
              expectInjectedHttp(page, sourceUrl, 500);
              await route.fulfill({
                status: 500,
                contentType: "application/json",
                body: JSON.stringify({ detail: "Fictional result-read interruption" }),
              });
            },
            { times: 1 },
          );
        }
        await page.waitForFunction(
          (path) =>
            Array.from(document.querySelectorAll("[data-action-path]")).some(
              (node) =>
                node.dataset.actionPath === path &&
                ["saving", "queued"].includes(node.dataset.actionState) &&
                node.getClientRects().length &&
                getComputedStyle(node).visibility !== "hidden",
            ),
          savedPath,
        );
        const savedId = await page.evaluate(
          (path) =>
            Array.from(document.querySelectorAll("[data-action-path]")).findLast(
              (node) =>
                node.dataset.actionPath === path &&
                ["saving", "queued", "waiting"].includes(node.dataset.actionState) &&
                node.getClientRects().length,
            )?.dataset.actionId,
          savedPath,
        );
        assert.ok(savedId, "The retried job owns its visible pending state");
        await onRetryPending?.();
        if (input) value = await input.inputValue();
        if (input && (await input.isEditable())) {
          await input.scrollIntoViewIfNeeded();
          await input.focus();
          if (/^setup\/(about|opening)$/.test(savedPath)) {
            await input.fill(value + " ");
            value += " ";
          } else if ((await input.getAttribute("id")) === "expense-words") {
            value += " next expense";
            await input.fill(value);
          }
        }
        if (!inputFocused && (await other.isVisible())) await other.focus();
        await page.evaluate(() => (window.__actionFocus = document.activeElement));
        await paints();
        before = await boxes();
        if (name === "review-decision")
          console.log(
            "REVIEW_LAYOUT_BEFORE " +
              JSON.stringify(
                await page.locator(".review-server-form").evaluate((form) => ({
                  scrollTop: form.scrollTop,
                  height: form.clientHeight,
                  scrollHeight: form.scrollHeight,
                  children: [...form.children].map((node) => ({
                    tag: node.tagName,
                    cls: node.className,
                    height: node.getBoundingClientRect().height,
                    text: node.textContent.slice(0, 100),
                  })),
                })),
              ),
          );
        await snap("immediate-" + name + "-retry-pending");
        const response = page.waitForResponse((response) => response.request() === accepted, {
          timeout: 120000,
        });
        response.catch(() => {});
        await success.release();
        const committed = await response;
        if (!committed.ok()) assert.fail(await committed.text());
        if (workerResult) {
          await workerResult.ready;
          await expect(
            page.locator(`[data-action-id="${savedId}"][data-action-state="waiting"]`).first(),
          ).toBeVisible();
          await expect(
            page.locator(`[data-action-id="${savedId}"][data-action-state="saved"]`),
          ).toHaveCount(0);
          assert.equal(
            claimRequests,
            0,
            "A failed accepted-result read must never reclaim the Hand draft",
          );
          assert.equal(
            await page.evaluate(() => document.activeElement === window.__actionFocus),
            true,
            "A failed result read preserves focus",
          );
          await paints();
          check(before, await boxes(), "waiting");
          await snap("immediate-hand-result-read-waiting");
          await snap("immediate-hand-added-result-held");
          await workerResult.release();
          record("Held real added worker result remains visibly pending until delivery");
        }
        await page.waitForFunction(
          ({ id, path, body }) =>
            window.__directCompleted.some(
              (item) => item.id === id && item.path === path && item.body === body,
            ),
          { id: savedId, path: savedPath, body: savedBody },
          { timeout: 120000 },
        );
        if (name === "receipt-use" || name === "receipt-keep") {
          const reading = page.locator(
            `.just-added-row[data-result-id="${savedPath.split("/")[1]}"] .receipt-inline`,
          );
          await expect(
            reading.getByRole("button", { name: "Use the receipt", exact: true }),
          ).toHaveCount(0);
          await expect(reading.getByRole("status").first()).toBeVisible();
        }
        if (name === "review-separate")
          await expect
            .poll(() => originalContainer.evaluate((node) => node.isConnected))
            .toBe(false);
        await paints();
        const after = await boxes();
        if (name === "review-decision")
          console.log(
            "REVIEW_LAYOUT_AFTER " +
              JSON.stringify(
                await page.locator(".review-server-form").evaluate((form) => ({
                  scrollTop: form.scrollTop,
                  height: form.clientHeight,
                  scrollHeight: form.scrollHeight,
                  children: [...form.children].map((node) => ({
                    tag: node.tagName,
                    cls: node.className,
                    height: node.getBoundingClientRect().height,
                    text: node.textContent.slice(0, 100),
                  })),
                })),
              ),
          );
        await dialogNotice();
        await snap("immediate-" + name + "-saved");
        check(before, after, "saved");
        const focus = await page.evaluate(() => ({
          connected: window.__actionFocus?.isConnected,
          same: document.activeElement === window.__actionFocus,
        }));
        assert.ok(
          focus.same || (!focus.connected && allowContinuation),
          name + " success moved focus away from the chosen control",
        );
        if (input && after[0]) {
          const current = await handles[0].evaluate((node) => ({
            connected: node.isConnected,
            value: node.value,
            focused: document.activeElement === node,
          }));
          if (!current.connected) assert.ok(allowContinuation, name + " removed its input");
          else {
            assert.equal(current.value, value, name + " changed the input");
            if (inputFocused) assert.ok(current.focused, name + " moved input focus");
          }
        }
        const result = await page.evaluate(
          ({ id, path, body }) =>
            window.__directCompleted.findLast(
              (item) => item.id === id && item.path === path && item.body === body,
            )?.result,
          { id: savedId, path: savedPath, body: savedBody },
        );
        const requestBody = JSON.parse(savedBody || "{}"),
          source = savedPath.match(
            /^(drafts\/[^/]+)\/(hand-add|usual|bill|approve-accounts|receipt-choice)$|^(statements\/[^/]+)\/apply$/,
          );
        const read = async (path) => {
          const response = await page.request.get(base + "api/" + path);
          assert.ok(response.ok());
          return response.json();
        };
        const truth =
          method === "DELETE"
            ? await read("trash")
            : savedPath === "setup/import"
              ? {
                  sessions: await Promise.all(
                    requestBody.sessions.map((id) => read("statements/" + id)),
                  ),
                }
              : source
                ? await read(source[1] || source[3])
                : await committed.json();
        const outcome = committedOutcome(
          name,
          savedPath,
          requestBody,
          result,
          truth,
          committed.status(),
        );
        let visibleSaved;
        const acknowledged = page
          .locator(`[data-action-id="${savedId}"][data-action-state="saved"]:visible`)
          .first();
        if (beforeSavedCheck) await beforeSavedCheck();
        // An optional acknowledgement may be replaced by its destination at any moment (setup
        // import unmounts its step): wait until it says Saved. or is gone, then check that outcome.
        let owned = requireAcknowledgement;
        if (requireAcknowledgement) await expect(acknowledged).toContainText("Saved.");
        else if (await acknowledged.count()) {
          let seen;
          await expect
            .poll(async () => {
              if (!(await acknowledged.count())) return (seen = "gone");
              const text = await acknowledged.textContent({ timeout: 1000 }).catch(() => null);
              seen = text === null ? "gone" : text.includes("Saved.") ? "saved" : "pending";
              return seen;
            })
            .not.toBe("pending");
          owned = seen === "saved";
        }
        if (owned) visibleSaved = "Owned Saved. acknowledgement";
        else {
          if (
            originalContainer &&
            allowContinuation &&
            ((await originalContainer.getAttribute("role")) === "dialog" ||
              name === "queue-discard")
          )
            await expect
              .poll(() => originalContainer.evaluate((node) => node.isConnected))
              .toBe(false);
          if (name === "statement-discard") {
            await expect(page.locator(".statement-current")).toHaveCount(0);
            await expect(
              page
                .getByRole("region", { name: "Statement details", exact: true })
                .getByRole("alert"),
            ).toHaveCount(0);
          }
          const removed = page
            .locator(".trash-result-row .trash-outcome")
            .filter({ hasText: "Removed for good." });
          const destination =
            name === "statement-apply"
              ? page.getByRole("heading", { name: "Statement applied", exact: true })
              : name === "setup-import"
                ? page.locator(".first-run-done")
                : name === "setup-opening"
                  ? page.getByText(/Your (earlier )?opening balances are saved/)
                  : name === "bill"
                    ? page.getByText("Bill saved", { exact: true })
                    : name === "usual-payment" || name === "receipt-use" || name === "receipt-keep"
                      ? page.locator(".just-added")
                      : name === "account-create"
                        ? page.locator(".statement-current")
                        : name === "restore" ||
                            name === "queue-restore" ||
                            name === "statement-restore"
                          ? page
                              .locator(".trash-result-row")
                              .getByRole("button", { name: "Restored", exact: true })
                          : name === "delete" || name === "delete-before-removal"
                            ? page.locator(".retention-notice")
                            : name === "trash-removal" || name === "empty-trash"
                              ? (await removed.count())
                                ? removed
                                : page.getByText("Trash is empty.", { exact: true })
                              : name === "statement-discard"
                                ? page.locator("#statement-discarded")
                                : name === "queue-discard"
                                  ? page.locator(".drafts-page")
                                  : ["review-decision", "review-followup"].includes(name) &&
                                      (await page.getByRole("dialog").count())
                                    ? page
                                        .getByRole("dialog")
                                        .getByRole("status")
                                        .filter({ hasText: /Review saved|Marked for follow-up/ })
                                    : name === "review-merge"
                                      ? page.locator(".review-settled")
                                      : name.startsWith("review-")
                                        ? page.locator(".review-notice")
                                        : null;
          assert.ok(destination, name + " has neither visible Saved nor its real destination");
          await expect(destination.first()).toBeVisible();
          visibleSaved = "Destination: " + name;
        }
        if (afterSavedCheck) await afterSavedCheck();
        await assertOwnAlertsClear(page, expect, alertOwner);
        const evidence = {
          action: name,
          id: savedId,
          url: accepted.url(),
          method,
          failed: true,
          saved: true,
          visibleSaved,
          outcomeChecked: true,
          ownAlertsCleared: true,
          usable,
          sidebarOnly: sidebarOnly.has(name),
          input: input ? "measured" : "no input in this action",
          before,
          after,
          outcome,
        };
        coveredAction(page, name, evidence);
        console.log("ACTION_COVERAGE " + JSON.stringify(evidence));
        record(
          "held failure and committed Retry: " +
            name +
            "; exact request/result, named usable control, input/action/heading geometry and focus across paints",
        );
      } finally {
        if (observeClaim) page.off("request", observeClaim);
        await workerResult?.release();
        await success.release();
      }
      // Deliberately finish a form kept open by the test's newer focus/typing.
      if (
        closeAfter &&
        container &&
        (await container.isVisible()) &&
        (await container.getAttribute("role")) === "dialog"
      ) {
        const close = container
          .getByRole("button", { name: /^(Cancel|Close|Back to checklist)$/ })
          .first();
        if (await close.count())
          await close.click({ timeout: 3000 }).catch(async (error) => {
            if (await container.count()) throw error;
          });
      }
      if (/^setup\/(about|opening)$/.test(path) && (await button.isVisible())) await button.click();
      return { buttonBox: before[1], outcome: accepted };
    } finally {
      await failure.release();
    }
  };
}

/** Exercise real controls against a refusal held before the server, then Retry.
 * The ordinary suites separately cover all persisted financial results. */
export async function runDirectStates({
  page,
  base,
  persona,
  stage,
  expect,
  control,
  go,
  quiesce,
  snap = async () => {},
  record,
  errors = [],
}) {
  const get = async (path) => {
    const response = await fetch(base + "api/" + path);
    assert.ok(response.ok);
    return response.json();
  };
  const post = async (path, body = {}) => {
    const response = await fetch(base + "api/" + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    assert.ok(response.ok, await response.clone().text());
    return response.json();
  };
  const action = directAction({ page, base, expect, snap, record });
  let form, dialog;

  if (
    process.env.BROWSER_DIRECT_REMAINING !== "1" &&
    process.env.BROWSER_DIRECT_REVIEW_ONLY !== "1"
  ) {
    await quiesce();
    await control("reset-review", {});
    await control("drafts", { persona, empty: true });
    await control("gate", { state: "ready" });
    // Hand addition and Edit entry use the same complete form.
    const scenario = await control("scenario", { mode: "ready" });
    const hand = await control("finish", { queued: true });
    await go("queue/?draft=" + hand.id);
    await page.getByRole("button", { name: "Finish it yourself", exact: true }).click();
    form = page.getByRole("article", { name: "Finish it yourself", exact: true });
    await form.getByLabel("Date", { exact: true }).fill(stage.env.DASHBOARD_TODAY);
    await form.getByLabel("Notes", { exact: true }).fill("Fictional immediate hand note");
    const claimed = await get("drafts/" + hand.id);
    assert.equal(claimed.state, "queued");
    assert.ok(claimed.claim);
    assert.ok(!claimed.finished_by);
    await action("hand-add", form.locator(".detail-footer .primary"), "**/api/drafts/*/hand-add", {
      input: form.getByLabel("Notes", { exact: true }),
      container: form,
    });
    let result;
    await expect
      .poll(
        async () => {
          result = await get("drafts/" + hand.id);
          return result.state;
        },
        { timeout: 120000 },
      )
      .toBe("added");
    await form.getByRole("button", { name: "Back to Queue", exact: true }).click();
    await control("finish", { clear: true });
    await go("queue/?correct=" + result.result.entry_id);
    form = page.getByRole("article", { name: "Edit entry", exact: true });
    await form
      .getByLabel("Description", { exact: true })
      .fill("Fictional correction kept on failure");
    const posting = form.locator(".hand-posting").first();
    await posting.getByLabel("Total cost", { exact: true }).check();
    await posting
      .getByLabel("Cost currency", { exact: true })
      .fill(scenario.currency === "EUR" ? "GBP" : "EUR");
    for (const amount of ["0", "-1"]) {
      await posting.getByLabel("Cost amount", { exact: true }).fill(amount);
      await form.getByRole("button", { name: "Save", exact: true }).click();
      await expect(form).toContainText(
        "A cost is always positive. For a refund, make the amount negative and keep the cost positive.",
      );
      await expect(posting.getByLabel("Cost amount", { exact: true })).toHaveValue(amount);
    }
    await snap("immediate-cost-refused");
    await posting.getByLabel("Total cost", { exact: true }).uncheck();
    // The uncertain-save notice must reserve its content-sized space even when hidden.
    const saveNotice = form.locator("#cancel-save-unknown"),
      description = form.getByLabel("Description", { exact: true });
    const noticeHeight = () => saveNotice.evaluate((node) => node.getBoundingClientRect().height),
      descriptionY = () =>
        description.evaluate(
          (node) =>
            node.getBoundingClientRect().y - node.closest("article").getBoundingClientRect().y,
        );
    await expect(saveNotice).toHaveCount(1);
    await expect(saveNotice).toBeVisible();
    const idleNotice = await noticeHeight(),
      idleDescription = await descriptionY();
    await expect(saveNotice).toHaveAttribute("aria-live", "polite");
    await expect(saveNotice).toHaveText("");
    assert.equal(
      await saveNotice.evaluate(
        (node) =>
          !!(
            node.closest(".hand-save-status") &&
            node.closest("article").querySelector(".detail-footer").compareDocumentPosition(node) &
              Node.DOCUMENT_POSITION_FOLLOWING
          ),
      ),
      true,
      "Correction status lives after the footer",
    );
    assert.ok(idleNotice > 0, "The inactive correction notice reserves its wrapped text height");
    await description.scrollIntoViewIfNeeded();
    await snap("immediate-correction-idle");
    const checkNotice = async (visible) => {
      await expect(saveNotice).toBeVisible();
      if (visible) {
        await expect(saveNotice).toContainText("Save’s result is unknown.");
      } else {
        await expect(saveNotice).toHaveText("");
      }
      const height = await noticeHeight(),
        fieldY = await descriptionY();
      assert.equal(height, idleNotice, "The notice keeps the same height across Save states");
      assert.ok(
        Math.abs(fieldY - idleDescription) <= 2,
        "Save status preserves the description position",
      );
    };
    await action(
      "correction",
      form.locator(".detail-footer .primary"),
      "**/api/entries/*/corrections/*",
      {
        input: description,
        container: form,
        onPending: () => checkNotice(true),
        onFailed: () => checkNotice(false),
        onRetryPending: () => checkNotice(false),
      },
    );
    await expect(page.getByText("Correction saved", { exact: true })).toBeVisible();
    await form.getByLabel("Notes", { exact: true }).fill("Kept after the first correction");
    await form.getByRole("button", { name: "Back to Queue", exact: true }).click();
    await expect(page).toHaveURL(base + "queue/");
    await go("queue/?correct=" + result.result.entry_id);
    form = page.getByRole("article", { name: "Edit entry", exact: true });
    await expect(form).not.toContainText("The saved entry changed");
    await expect(form.getByLabel("Notes", { exact: true })).not.toHaveValue(
      "Kept after the first correction",
    );
    record("explicit Back discards correction recovery; reopening uses the current saved entry");
    if (process.env.BROWSER_DIRECT_HAND_ONLY === "1") return;
    // Each rule lifecycle operation shares the FIFO while unrelated rules remain usable.
    await quiesce();
    await control("reset-review", {});
    await control("drafts", { persona, empty: true });
    const ruleSeed = await control("rules", {});
    for (const [name, label] of [
      ["rule-pause", "Pause"],
      ["rule-resume", "Resume"],
      ["rule-end", "End"],
      ["rule-restore", "Restore"],
      ["rule-remove", "Remove"],
      ["rule-restore-removed", "Restore"],
    ]) {
      await go("forecast/?section=rules");
      const row = page.getByRole("article", { name: "Birch rent", exact: true });
      await expect(row).toBeVisible();
      await action(
        name,
        row.getByRole("button", { name: label, exact: true }),
        "**/api/rules/operations/*",
      );
    }
    await go("forecast/?section=rules");
    let row = page.getByRole("article", { name: "Iris cover", exact: true });
    await action(
      "rule-keep",
      row.getByRole("button", { name: "Keep", exact: true }),
      "**/api/rules/operations/*",
    );
    await go("forecast/?section=rules");
    row = page.getByRole("article", { name: "Fern rent", exact: true });
    await action(
      "rule-catch-up",
      row.getByRole("button", { name: "Move past last payment", exact: true }),
      "**/api/rules/operations/*",
    );
    await go("forecast/?section=rules");
    row = page.getByRole("article", { name: "Birch rent", exact: true });
    await row.getByRole("button", { name: "Edit rule", exact: true }).click();
    dialog = page.getByRole("dialog", { name: "Edit rule", exact: true });
    await dialog.getByLabel("Description", { exact: true }).fill("Birch immediate rule");
    await action(
      "rule-edit",
      dialog.locator(".dialog-footer .primary"),
      "**/api/rules/operations/*",
      { input: dialog.getByLabel("Description", { exact: true }), container: dialog },
    );
    await expect(dialog).toHaveCount(0, { timeout: 30000 });
    // The remaining rule controls get the same success/failure evidence.
    await go("forecast/?section=rules");
    await page.getByRole("button", { name: "New rule", exact: true }).click();
    dialog = page.getByRole("dialog", { name: "New rule", exact: true });
    await dialog.getByLabel("Description", { exact: true }).fill("Willow immediate rule");
    await dialog.getByLabel("Amount", { exact: true }).fill("12.50");
    await dialog.getByLabel("Paying account", { exact: true }).selectOption(ruleSeed.pay);
    await dialog.getByLabel("Category or investment", { exact: true }).selectOption({ index: 1 });
    await action(
      "new-rule",
      dialog.locator(".dialog-footer .primary"),
      "**/api/rules/operations/*",
      { input: dialog.getByLabel("Description", { exact: true }), container: dialog },
    );
    await page.getByRole("button", { name: "Refresh rules", exact: true }).click();
    await expect(
      page.getByRole("article", { name: "Willow immediate rule", exact: true }),
    ).toBeVisible();
    for (const [name, label, title] of [
      ["suggestion-confirm", "Confirm rule", "Mallow workshop"],
      ["suggestion-dismiss", "Dismiss", "Olive workshop"],
    ]) {
      const suggestion = page
        .locator(".rules-suggestions article")
        .filter({ has: page.getByRole("heading", { name: title, exact: true }) });
      await action(
        name,
        suggestion.getByRole("button", { name: label, exact: true }),
        "**/api/rules/operations/*",
        {
          container: suggestion,
          other: page.getByRole("button", { name: "Refresh rules", exact: true }),
        },
      );
      await page.mouse.move(1, 1);
      await page.getByRole("button", { name: "Refresh rules", exact: true }).click();
      if (name === "suggestion-confirm")
        await expect(page.getByRole("article", { name: title, exact: true })).toBeVisible();
      else await expect(suggestion).toHaveCount(0);
    }
    // A bill is unpaid throughout; its save does not produce an expense.
    await quiesce();
    await control("reset-review", {});
    await control("drafts", { persona, empty: true });
    const varying = await control("varying", {});
    await go("add/");
    await page.locator("#expense-words").fill("Hearth Energy 125.25 " + varying.currency);
    const guess = page.getByRole("complementary", { name: "Usual payment" });
    await guess.getByLabel("Bill only. Not paid yet", { exact: true }).check();
    await action(
      "bill",
      guess.getByRole("button", { name: "Save bill", exact: true }),
      "**/api/drafts/*/bill",
    );
    await expect
      .poll(
        async () =>
          (await get("rules")).rules.find((rule) => rule.id === varying.rule_id)?.bill?.amount,
        { timeout: 120000 },
      )
      .toBe("125.25");
    await go("forecast/?section=rules");
    await page
      .getByRole("article", { name: "Hearth Energy", exact: true })
      .getByRole("button", { name: "Edit rule", exact: true })
      .click();
    dialog = page.getByRole("dialog", { name: "Edit rule", exact: true });
    await action(
      "remove-bill",
      dialog.getByRole("button", { name: /^Remove .* bill$/ }),
      "**/api/rules/operations/*",
      { container: dialog },
    );
    await expect
      .poll(
        async () =>
          (await get("rules")).rules.find((rule) => rule.id === varying.rule_id)?.bill || null,
      )
      .toBe(null);
  }
  if (process.env.BROWSER_DIRECT_REVIEW_ONLY !== "1") {
    // Account consent is checked by the worker; receipt choices require their own committed correction.
    await quiesce();
    await control("reset-workflows", {});
    await control("drafts", { persona, empty: true });
    await control("gate", { state: "ready" });
    await control("scenario", { mode: "new-root" });
    const approval = await post("drafts", { text: "Fictional shared purchase" });
    await post("drafts/" + approval.id + "/save");
    await expect
      .poll(async () => (await get("drafts/" + approval.id)).state, { timeout: 120000 })
      .toBe("question");
    await go("queue/?draft=" + approval.id);
    form = page.getByRole("article", { name: "Item details", exact: true });
    await action(
      "account-approval",
      form.getByRole("button", { name: "Create and add", exact: true }),
      "**/api/drafts/*/approve-accounts",
      { container: form },
    );
    await expect
      .poll(async () => (await get("drafts/" + approval.id)).state, { timeout: 120000 })
      .toBe("added");
    for (const choice of ["keep", "use"]) {
      await quiesce();
      await control("reset-workflows", {});
      await control("drafts", { persona, empty: true });
      await control("rules", {});
      await control("receipt-answer", { amount: "120.00" });
      await go("add/");
      const words = page.locator("#expense-words");
      await words.fill("Birch rent today");
      const receipt = await fetch(base + "__test/receipt", { method: "POST" });
      await page.getByLabel("Upload files", { exact: true }).setInputFiles({
        name: "Fictional-coverage-receipt.png",
        mimeType: "image/png",
        buffer: Buffer.from(await receipt.arrayBuffer()),
      });
      await expect(page.locator(".pending-upload")).toHaveCount(0);
      const usual = await action(
        "usual-payment",
        page
          .getByRole("complementary", { name: "Usual payment" })
          .getByRole("button", { name: "Add as usual", exact: true }),
        "**/api/drafts/*/usual",
        { input: words },
      );
      const receiptPath = usual.outcome
        .url()
        .slice((base + "api/").length)
        .replace(/\/usual$/, "");
      assert.match(receiptPath, /^drafts\/[a-f0-9]{32}$/);
      let receiptDraft;
      await expect
        .poll(
          async () => {
            receiptDraft = await get(receiptPath);
            return receiptDraft?.receipt_reading?.state;
          },
          { timeout: 120000 },
        )
        .toBe("question");
      const reading = page.locator(
        `.just-added-row[data-result-id="${receiptDraft.id}"] .receipt-inline`,
      );
      const text = (await words.inputValue()) + " later";
      const nextMatch = (url) =>
        url.pathname.endsWith("/api/rules/match") && url.searchParams.get("text") === text;
      const fresh = await holdResult(page, nextMatch, { repeat: true, limit: 15000 });
      const stale = await holdResult(page, nextMatch, {
        limit: 15000,
        transform: (body) => JSON.stringify({ ...JSON.parse(body.toString()), fresh: false }),
      });
      try {
        await words.fill(text);
        await stale.ready;
        await stale.release();
        const catchingUp = page.getByText("Suggestions are catching up.", { exact: true });
        await expect(catchingUp).toBeVisible();
        await action(
          "receipt-" + choice,
          reading.getByRole("button", {
            name: choice === "keep" ? "Keep the entry" : "Use the receipt",
            exact: true,
          }),
          "**/api/drafts/*/receipt-choice",
          {
            input: words,
            onFailed: async () => {
              await fresh.ready;
              await fresh.release();
              await expect(catchingUp).toHaveCount(0);
            },
          },
        );
      } finally {
        await stale.release();
        await fresh.release();
      }
      const saved = await get(receiptPath);
      assert.equal(saved.receipt_reading.state, "done");
      assert.ok(saved.receipt_reading.result.commit_id);
    }
    if (process.env.BROWSER_DIRECT_RECEIPT_ONLY === "1") return;
    // Delete, Restore and permanent removal use a recent, wholly fictional entry.
    await quiesce();
    await control("reset-review", {});
    await control("drafts", { persona, empty: true });
    const retained = await control("retention", {});
    async function deleteEntry(name) {
      await go("explorer/?month=2026-11&entry=" + retained.plain);
      await page
        .locator("#transaction-inspector")
        .getByRole("button", { name: "Delete", exact: true })
        .click();
      dialog = page.getByRole("dialog", { name: "Move this entry to Trash?", exact: true });
      await dialog.getByLabel("Reason (optional)").fill("Fictional immediate deletion");
      await action(
        name,
        dialog.locator(".dialog-footer .destructive-filled"),
        "**/api/retention/operations/*",
        { input: dialog.getByLabel("Reason (optional)"), container: dialog },
      );
      await expect(dialog).toHaveCount(0, { timeout: 120000 });
    }
    await deleteEntry("delete");
    await go("trash/");
    const restored = await action(
      "restore",
      page.locator(".trash-row").getByRole("button", { name: "Restore", exact: true }),
      "**/api/retention/operations/*",
    );
    await expect(page.locator(".trash-row")).toHaveCount(0, { timeout: 120000 });
    const acknowledgement = page
      .locator(".trash-result-row")
      .getByRole("button", { name: "Restored", exact: true });
    await expect(acknowledgement).toBeVisible();
    const savedBox = await acknowledgement.boundingBox();
    for (const key of ["x", "y"])
      assert.ok(
        Math.abs(restored.buttonBox[key] - savedBox[key]) <= 2,
        "Restore acknowledgement stays in the pending row",
      );
    await snap("immediate-restore-saved");
    await deleteEntry("delete-before-removal");
    await go("trash/");
    await page
      .locator(".trash-row")
      .getByRole("button", { name: "Delete now", exact: true })
      .click();
    dialog = page.getByRole("dialog", { name: "Delete this item for good?", exact: true });
    await action(
      "trash-removal",
      dialog.locator(".dialog-footer .destructive-filled"),
      "**/api/retention/operations/*",
      { container: dialog },
    );
    await expect(dialog).toHaveCount(0, { timeout: 120000 });
    // Queue removal remains in its own slot until DELETE commits; restore uses the shared completion path.
    await quiesce();
    await control("reset-review", {});
    await control("drafts", { persona, empty: true });
    await control("add-pause", { enabled: true });
    const queued = await control("retention-queue", {});
    await go("queue/?draft=" + queued.editing);
    form = page.getByRole("article", { name: "Item details", exact: true });
    await action(
      "queue-discard",
      form.getByRole("button", { name: "Discard", exact: true }),
      "**/api/drafts/" + queued.editing,
      {
        method: "DELETE",
        input: form.getByRole("textbox", { name: "Your words", exact: true }),
        container: form,
      },
    );
    assert.ok((await get("trash")).items.some((item) => item.id === queued.editing));
    await go("trash/");
    let queueRow = page.locator(".trash-row").filter({ hasText: "Willow saved words" });
    await action(
      "queue-restore",
      queueRow.getByRole("button", { name: "Restore", exact: true }),
      "**/api/retention/operations/*",
    );
    assert.equal((await get("drafts/" + queued.editing)).state, "editing");
    const statementDraft = await control("retention-saved-statement", {});
    await go("queue/?session=" + statementDraft.id);
    await action(
      "statement-discard",
      page.getByRole("button", { name: "Discard", exact: true }),
      "**/api/statements/" + statementDraft.id,
      {
        method: "DELETE",
        container: page.getByRole("region", { name: "Statement details", exact: true }),
      },
    );
    assert.ok((await get("trash")).items.some((item) => item.id === statementDraft.id));
    await go("trash/");
    queueRow = page.locator(".trash-row").filter({ hasText: "Willow-saved-statement.pdf" });
    await action(
      "statement-restore",
      queueRow.getByRole("button", { name: "Restore", exact: true }),
      "**/api/retention/operations/*",
    );
    assert.equal((await get("statements/" + statementDraft.id)).state, "saved");
    for (const name of ["Willow coverage first", "Willow coverage second"]) {
      const draft = await post("drafts", { text: name });
      const deleted = await fetch(base + "api/drafts/" + draft.id, { method: "DELETE" });
      assert.equal(deleted.status, 204);
    }
    await go("trash/");
    await page.getByRole("button", { name: "Empty Trash", exact: true }).click();
    dialog = page.getByRole("dialog", { name: "Empty Trash?", exact: true });
    await action(
      "empty-trash",
      dialog.locator(".dialog-footer .destructive-filled"),
      "**/api/retention/operations/*",
      { container: dialog },
    );
    assert.equal((await get("trash")).items.length, 0);
    await control("add-pause", { enabled: false });
  }
  // A real bank statement yields pending entries for Review in every persona.
  await quiesce();
  await control("reset-workflows", {});
  await control("drafts", { persona, empty: true });
  const caseId =
      page.context().browser().browserType().name() +
      "-" +
      (await page.evaluate(() =>
        matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light",
      )) +
      "-" +
      page.viewportSize().width,
    statementName = "Fictional-immediate-" + caseId + ".csv";
  const reader = await control("reader-scenario", { extension: "csv", tag: "immediate-" + caseId });
  const fileResponse = await fetch(base + "__test/reader-file?extension=csv", { method: "POST" });
  assert.ok(fileResponse.ok);
  await go("add/");
  await page.getByLabel("Upload files", { exact: true }).setInputFiles({
    name: statementName,
    mimeType: "text/csv",
    buffer: Buffer.from(await fileResponse.arrayBuffer()),
  });
  await expect(page.locator(".pending-upload")).toHaveCount(0);
  await expect(page.locator(".file-interpretation")).toContainText("Statement");
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  let session;
  await expect
    .poll(
      async () => {
        session = (await get("statements")).sessions.find(
          (item) => item.original_name === statementName,
        );
        return session?.state;
      },
      { timeout: 30000 },
    )
    .toBe("found");
  await go("queue/?session=" + session.id);
  await page.getByRole("button", { name: "Review checklist", exact: true }).click();
  for (const { row } of session.plan.items.filter((item) => item.needs_user))
    await page
      .getByRole("combobox", { name: "Decision for " + row.description, exact: true })
      .selectOption("pending");
  await expect(page.getByRole("button", { name: "Review apply", exact: true })).toBeEnabled();
  await page.getByRole("button", { name: "Review apply", exact: true }).click();
  dialog = page.getByRole("dialog", { name: "Apply this statement?", exact: true });
  const otherStatement = await control("retention-saved-statement", { locked: true });
  await control("worker-hold", {});
  const heldResult = await holdResult(page, base + "api/statements/" + session.id);
  let releaseCancel = () => {},
    cancelDeadline,
    terminalResult;
  try {
    await dialog.getByRole("button", { name: "Apply statement", exact: true }).click();
    await heldResult.ready;
    await expect(dialog.locator('[data-action-state="saving"]')).toBeVisible();
    await dialog.getByRole("button", { name: "Back to checklist", exact: true }).click();
    const cancel = page.getByRole("button", { name: "Cancel queued apply", exact: true });
    await expect(cancel).toBeEnabled();
    const laterRequests = [];
    const observeLater = (request) => {
      if (request.url() === base + "api/settings/name" && request.method() === "POST")
        laterRequests.push(request);
    };
    page.on("request", observeLater);
    await page.locator(".identity:visible").click();
    const settings = page.getByRole("dialog", { name: "Settings", exact: true }),
      name = settings.getByLabel("Name", { exact: true }),
      originalName = await name.inputValue();
    await name.fill(originalName + " temporary");
    await name.fill(originalName);
    await settings.getByRole("button", { name: "Save changes", exact: true }).click();
    await expect(
      settings.locator('[data-action-path="settings/name"][data-action-state="queued"]'),
    ).toBeVisible();
    assert.equal(laterRequests.length, 0, "Metadata cannot overtake accepted Apply");
    await settings.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(cancel).toBeEnabled();
    const cancelUrl = base + "api/statements/" + session.id + "/cancel",
      cancelFailures = [];
    let confirmServer, rejectServer;
    const cancelGate = new Promise((resolve) => (releaseCancel = resolve)),
      serverCancelled = new Promise((resolve, reject) => {
        confirmServer = resolve;
        rejectServer = reject;
      });
    cancelDeadline = setTimeout(
      () => rejectServer(new Error("No real Cancel confirmation reached the reply gate")),
      30000,
    );
    cancelDeadline.unref?.();
    serverCancelled.catch(() => {});
    await page.route(
      cancelUrl,
      forward(
        page,
        async (response, route) => {
          assert.equal(response.status(), 200);
          const truth = await response.json();
          assert.equal(truth.state, "review");
          assert.equal(truth.error, null);
          clearTimeout(cancelDeadline);
          confirmServer();
          await cancelGate;
          expectInjectedHttp(page, cancelUrl, 500);
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({
              detail: "Fictional lost Cancel response after server cancellation",
            }),
          });
        },
        { failures: cancelFailures },
      ),
      { times: 1 },
    );
    const cancelled = page.waitForResponse(
      (response) => response.url() === cancelUrl && response.request().method() === "POST",
    );
    cancelled.catch(() => {});
    await cancel.click();
    await serverCancelled;
    terminalResult = await holdResult(page, base + "api/statements/" + session.id, {
      accept: (body) => JSON.parse(body).state === "review",
    });
    assert.equal((await get("statements/" + session.id)).state, "review");
    await heldResult.release();
    await terminalResult.ready;
    assert.equal(
      laterRequests.length,
      0,
      "Apply retains FIFO while the real terminal result is held",
    );
    await expect(page.locator(".statement-current .action-state.saved")).toHaveCount(0);
    await snap("immediate-statement-real-review-result-held");
    const sameView = await page
      .getByRole("region", { name: "Statement details", exact: true })
      .elementHandle();
    await page.locator(".statement-history summary").click();
    await page.locator('.statement-history a[href$="?session=' + otherStatement.id + '"]').click();
    const password = page.getByLabel("PDF password", { exact: true });
    await password.fill("Fictional newer password");
    await expect(page.getByRole("button", { name: "Open PDF", exact: true })).toBeEnabled();
    await expect(page.getByRole("button", { name: "Discard", exact: true })).toBeEnabled();
    await password.focus();
    const passwordBox = await password.boundingBox();
    assert.equal(
      await sameView.evaluate((node) => node.isConnected),
      true,
      "Selecting another session keeps the same mounted StatementDetail",
    );
    await snap("immediate-other-statement-while-apply-waits");
    const laterResponse = page.waitForResponse(
      (response) =>
        response.url() === base + "api/settings/name" && response.request().method() === "POST",
    );
    laterResponse.catch(() => {});
    await terminalResult.release();
    const metadataSaved = await laterResponse;
    assert.equal(metadataSaved.status(), 200);
    assert.equal(laterRequests.length, 1);
    page.off("request", observeLater);
    await expect(password).toHaveValue("Fictional newer password");
    await expect(password).toBeFocused();
    await expect(page.getByRole("button", { name: "Open PDF", exact: true })).toBeEnabled();
    await expect(
      page.getByRole("region", { name: "Statement details", exact: true }).getByRole("alert"),
    ).toHaveCount(0);
    const afterPassword = await password.boundingBox();
    for (const key of ["x", "y"])
      assert.ok(
        Math.abs(passwordBox[key] - afterPassword[key]) <= 2,
        "Another session finishing keeps the password field still",
      );
    await snap("immediate-other-statement-after-apply-cancel");
    record(
      "same mounted statement view keeps another locked session usable with newer password, focus and geometry while Cancel reply is held",
    );
    await page.locator('.statement-history a[href$="?session=' + session.id + '"]').click();
    await expect(page.locator(".statement-current .action-feedback")).toContainText(
      "Apply cancelled. Your checklist is kept.",
    );
    await expect(page.getByRole("button", { name: "Discard", exact: true })).toBeDisabled();
    releaseCancel();
    const cancellation = await cancelled;
    assert.equal(cancellation.status(), 500);
    assert.deepEqual(cancelFailures, []);
    await expect(page.getByRole("button", { name: "Discard", exact: true })).toBeEnabled();
    await expect(
      page.getByRole("region", { name: "Statement details", exact: true }).getByRole("alert"),
    ).toHaveCount(0);
    record(
      "a Cancel reply lost after off-screen confirmation stays quiet after returning to its statement",
    );
    await expect(page.locator(".statement-current .action-state.failed")).toHaveCount(0);
    await expect(page.locator(".statement-current .action-state.saved")).toHaveCount(0);
    await snap("immediate-statement-cancelled-worker-result");
    record(
      "held worker result GET: page-initiated Apply can be cancelled, and real terminal review ends quietly without Saved",
    );
  } finally {
    clearTimeout(cancelDeadline);
    releaseCancel();
    await heldResult.release();
    await terminalResult?.release();
    await control("worker-hold", { release: true });
  }
  await missingStatementResult({ page, base, session, expect, control, snap, record });
  await page.getByRole("button", { name: "Review apply", exact: true }).click();
  dialog = page.getByRole("dialog", { name: "Apply this statement?", exact: true });
  await action(
    "statement-apply",
    dialog.getByRole("button", { name: "Apply statement", exact: true }),
    "**/api/statements/*/apply",
    { container: dialog },
  );
  await expect(page.getByRole("heading", { name: "Statement applied", exact: true })).toBeVisible({
    timeout: 120000,
  });
  await go("review/");
  const reviewRow = page.locator(".review-rest-row").filter({ hasText: "Paper Kite Market" });
  if (!(await reviewRow.count())) await page.getByRole("button", { name: /Show .* more/ }).click();
  await reviewRow.first().getByRole("button", { name: "Review", exact: true }).click();
  dialog = page.getByRole("dialog");
  await dialog.getByLabel("Ledger account", { exact: true }).fill("Expenses:Groceries");
  await dialog
    .getByLabel("Notes (optional)", { exact: true })
    .fill("Fictional review note retained on failure");
  await action(
    "review-decision",
    dialog.locator(".review-action-row .primary"),
    "**/api/review/actions",
    { input: dialog.getByLabel("Notes (optional)", { exact: true }), container: dialog },
  );
  await expect(dialog).toHaveCount(0, { timeout: 120000 });
  await runReviewCoverage({
    page,
    base,
    persona,
    stage,
    expect,
    control,
    go,
    quiesce,
    snap,
    record,
  });
  // First-run writes use the same queue without blocking Back or later typing.
  await quiesce();
  await control("reset-review", {});
  await control("drafts", { persona, empty: true });
  await control("first-run", {});
  try {
    await page.goto(base + "add/");
    const name = page.locator("#setup-name");
    await name.fill("Fictional immediate setup");
    await action("setup-about", page.locator(".setup-footer .primary"), "**/api/setup/about", {
      input: name,
      container: page.locator(".setup-content"),
    });
    await page.getByRole("button", { name: /Start from today/ }).click();
    await page.locator(".account-name").fill("Willow opening account");
    await page.locator(".account-balance").fill("120.00");
    await action("setup-opening", page.locator(".setup-footer .primary"), "**/api/setup/opening", {
      input: page.locator(".account-name"),
      container: page.locator(".setup-content"),
    });
    await expect(page.locator("#expense-words")).toBeVisible({ timeout: 120000 });
  } finally {
    await quiesce();
    await control("first-run", { restore: true });
  }
  await control("reset-review", {});
  await control("drafts", { persona, empty: true });
}

export async function runAccountCreate({
  page,
  base,
  persona,
  expect,
  control,
  go,
  quiesce,
  snap,
  record,
}) {
  await quiesce();
  await control("reset-workflows", {});
  await control("drafts", { persona, empty: true });
  await control("gate", { state: "ready" });
  const session = await control("retention-saved-statement", { currency_mismatch: "EUR" });
  await go("queue/?session=" + session.id);
  await page.getByRole("button", { name: "Add an account in EUR", exact: true }).click();
  const form = page.locator(".inline-account");
  await form.getByLabel("Name", { exact: true }).fill("Willow coverage account");
  const action = directAction({ page, base, expect, snap, record }),
    assignmentPath = base + "api/statements/" + session.id + "/account";
  // The account's Saved slot belongs to StatementAccount. Its next request assigns
  // the statement and removes that owner. Observe Saved before allowing that handoff.
  const assignment = await holdWrite(page, assignmentPath),
    discard = page.getByRole("button", { name: "Discard", exact: true });
  let discardBox;
  const position = () =>
    discard.evaluate((node) => {
      const box = node.getBoundingClientRect();
      return {
        x: box.x,
        y: box.y,
        documentX: box.x + scrollX,
        documentY: box.y + scrollY,
        scrollY,
        height: document.documentElement.scrollHeight,
        heading: document.querySelector("#statement-heading")?.textContent,
      };
    });
  try {
    await action(
      "account-create",
      form.getByRole("button", { name: "Create and assign account", exact: true }),
      "**/api/accounts",
      {
        input: form.getByLabel("Name", { exact: true }),
        container: form,
        requireAcknowledgement: true,
        beforeSavedCheck: async () => {
          await assignment.ready;
          await expect(discard).toBeEnabled();
          discardBox = await position();
        },
        afterSavedCheck: async () => {
          const held = await position();
          for (const key of ["x", "y"])
            assert.ok(
              Math.abs(discardBox[key] - held[key]) <= 2,
              "The held assignment moved the usable Discard target at " + key,
            );
          const response = page.waitForResponse(
            (r) => r.url() === assignmentPath && r.request().method() === "POST",
            { timeout: 120000 },
          );
          await assignment.release();
          assert.ok((await response).ok());
          await expect(page.locator(".statement-currency")).toHaveCount(0);
          await expect(page.locator(".statement-current")).toBeVisible();
          await expect(discard).toBeEnabled();
          await expect(discard).toBeFocused();
          const after = await position();
          // This explicit continuation changes the statement header and can clamp
          // phone scroll. Its surviving Discard control keeps the person's focus.
          console.log(
            "ACCOUNT_HANDOFF_POSITION " + JSON.stringify({ before: discardBox, held, after }),
          );
        },
      },
    );
    const settings = await (
      await fetch(
        base +
          "api/settings?account=" +
          encodeURIComponent("Liabilities:Credit Cards:Willow coverage account"),
      )
    ).json();
    assert.equal(settings.account_currency, "EUR");
    const assigned = await (await fetch(base + "api/statements/" + session.id)).json();
    assert.equal(assigned.assigned_account, "Liabilities:Credit Cards:Willow coverage account");
    record(
      "Account Saved is verified while assignment is held; Discard stays fixed through acknowledgement and keeps focus after the real assignment",
    );
  } finally {
    await assignment.release();
  }
  await quiesce();
  await control("reset-workflows", {});
}

export async function runReviewCoverage({
  page,
  base,
  persona,
  stage,
  expect,
  control,
  go,
  quiesce,
  snap,
  record,
}) {
  const action = directAction({ page, base, expect, snap, record }),
    get = async (path) => {
      const response = await fetch(base + "api/" + path);
      assert.ok(response.ok);
      return response.json();
    };
  let dialog;
  // The same synthetic review pair and pending entry exist in every persona.
  for (const kind of ["separate", "merge"]) {
    await quiesce();
    await control("reset-review", {});
    await control("drafts", { persona, empty: true });
    await control("review-action-scenario", {});
    if (kind === "separate") await publicationDialog({ page, expect, control, go, snap, record });
    await go("review/");
    const card = page
      .locator('.review-card[data-kind="duplicate"]')
      .filter({ hasText: "Meadow receipt" });
    if (kind === "separate")
      await action(
        "review-separate",
        card.getByRole("button", { name: "These are separate", exact: true }),
        "**/api/review/actions",
        { container: card },
      );
    else {
      await card.getByRole("button", { name: "Same expense", exact: true }).click();
      dialog = page.getByRole("dialog", { name: "Same expense?", exact: true });
      await action(
        "review-merge",
        dialog.locator(".review-action-row .primary"),
        "**/api/review/actions",
        { container: dialog },
      );
    }
    const review = await get("review/details");
    assert.ok(review.history.some((item) => item.action === kind));
  }
  await go("review/");
  if (
    !(await page.locator(".review-rest-row").filter({ hasText: "Willow review decision" }).count())
  )
    await page.getByRole("button", { name: /Show .* more/ }).click();
  await page
    .locator(".review-rest-row")
    .filter({ hasText: "Willow review decision" })
    .getByRole("button", { name: "Review", exact: true })
    .click();
  dialog = page.getByRole("dialog");
  await dialog.getByLabel("Ledger account", { exact: true }).fill("Expenses:Review Coverage");
  await action(
    "review-followup",
    dialog.getByRole("button", { name: "Mark for Follow-up", exact: true }),
    "**/api/review/actions",
    { input: dialog.getByLabel("Notes (optional)", { exact: true }), container: dialog },
  );
  assert.ok(
    Object.values((await get("review/details")).decisions).some(
      (item) => item.status === "followup",
    ),
  );
  const downloaded = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export decisions", exact: true }).click();
  const download = await downloaded,
    exportPath = stage.root + "/coverage-review.json";
  await download.saveAs(exportPath);
  const exported = JSON.parse(await readFile(exportPath, "utf8"));
  assert.ok(exported.transactions.some((row) => row.decision.status === "followup"));
  await quiesce();
  await control("reset-review", {});
  await control("review-action-scenario", {});
  await go("review/");
  await page.getByLabel("Import review decisions", { exact: true }).setInputFiles(exportPath);
  dialog = page.getByRole("dialog", { name: "Move saved decisions", exact: true });
  await action(
    "review-import",
    dialog.locator(".review-action-row .primary"),
    "**/api/review/actions",
    {
      container: dialog,
      other: dialog.getByRole("button", { name: "Keep for later", exact: true }),
    },
  );
  assert.ok((await get("review/details")).history.some((item) => item.action === "import"));
}

async function publicationDialog({ page, expect, control, go, snap, record }) {
  await go("add/");
  await control("data-refresh", { mode: "hold" });
  try {
    await control("data-refresh", { mode: "retry" });
    await page.evaluate(() => window.dispatchEvent(new Event("drafts-changed")));
    const notice = page.locator(".data-refresh-notice");
    await expect(notice).toBeVisible();
    await page.locator(".identity:visible").click();
    const dialog = page.getByRole("dialog", { name: "Settings", exact: true });
    await expect(dialog.getByLabel("Name", { exact: true })).toBeEditable();
    const order = await page.evaluate(() => {
      const notice = document.querySelector(".data-refresh-notice"),
        layer = document.querySelector(".dialog-layer"),
        dialog = layer.querySelector(".dialog"),
        a = notice.getBoundingClientRect(),
        b = dialog.getBoundingClientRect();
      return {
        overlap: a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top,
        notice: Number(getComputedStyle(notice).zIndex),
        dialog: Number(getComputedStyle(layer).zIndex),
      };
    });
    if (page.viewportSize().width <= 760)
      assert.ok(
        order.overlap,
        "The phone test must hold publication where the banner would cover the form",
      );
    assert.ok(order.notice < order.dialog, "Publication feedback must stay behind the open dialog");
    await page.evaluate(
      () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
    );
    await snap("immediate-publication-dialog");
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    record("held background publication cannot cover an open dialog; its fields remain editable");
  } finally {
    await control("data-refresh", { mode: "release" });
    await control("data-refresh", { mode: "wait" });
  }
}

// Missing result records must end the Apply wait without claiming that a save failed.
async function missingStatementResult({ page, base, session, expect, control, snap, record }) {
  const source = base + "api/statements/" + session.id,
    failures = [];
  let release, ready;
  let rejectReady;
  const gate = new Promise((resolve) => (release = resolve)),
    seen = new Promise((resolve, reject) => {
      ready = resolve;
      rejectReady = reject;
    });
  const timeout = setTimeout(
    () => rejectReady(new Error("No accepted Apply result read reached the 404 gate")),
    30000,
  );
  timeout.unref?.();
  seen.catch(() => {});
  const missing = async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const error = await guard(route, async () => {
      ready();
      await gate;
      expectInjectedHttp(page, source, 404);
      await route.fulfill({
        status: 404,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Fictional unavailable queued result" }),
      });
    });
    if (error && !gone(page, error)) failures.push(error);
  };
  await control("worker-hold", {});
  const post = forward(
    page,
    async (response, route) => {
      assert.equal(response.status(), 202);
      await page.route(source, missing);
      await route.fulfill({ response });
    },
    { failures },
  );
  await page.route(source + "/apply", post, { times: 1 });
  try {
    await page.getByRole("button", { name: "Review apply", exact: true }).click();
    let dialog = page.getByRole("dialog", { name: "Apply this statement?", exact: true });
    await dialog.getByRole("button", { name: "Apply statement", exact: true }).click();
    await seen;
    await dialog.getByRole("button", { name: "Back to checklist", exact: true }).click();
    await page.locator(".identity:visible").click();
    dialog = page.getByRole("dialog", { name: "Settings", exact: true });
    const name = dialog.getByLabel("Name", { exact: true }),
      original = await name.inputValue();
    await name.fill(original + " temporary");
    await name.fill(original);
    const later = page.waitForResponse(
      (response) =>
        response.url() === base + "api/settings/name" && response.request().method() === "POST",
    );
    later.catch(() => {});
    await dialog.getByRole("button", { name: "Save changes", exact: true }).click();
    await expect(
      dialog.locator('[data-action-path="settings/name"][data-action-state="queued"]'),
    ).toBeVisible();
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    release();
    const unknown = page.locator('.statement-current [data-action-state="interrupted"]');
    await expect(unknown).toContainText("may already have been saved");
    await expect(unknown).toContainText("statement history or Queue");
    await expect(unknown.getByRole("button", { name: "Retry", exact: true })).toHaveCount(0);
    assert.equal((await later).status(), 200);
    await page.unroute(source, missing);
    await page
      .locator(".draft-toolbar")
      .getByRole("button", { name: "Refresh", exact: true })
      .click();
    await expect(
      page.getByRole("region", { name: "Statement details", exact: true }).getByRole("alert"),
    ).toHaveCount(0);
    await expect(page.locator('.statement-current [data-action-state="saved"]')).toHaveCount(0);
    await unknown.scrollIntoViewIfNeeded();
    await snap("immediate-statement-result-unavailable");
    const cancelled = await page.request.post(source + "/cancel", { data: {} });
    assert.equal(cancelled.status(), 200);
    assert.equal((await cancelled.json()).state, "review");
    await page
      .locator(".draft-toolbar")
      .getByRole("button", { name: "Refresh", exact: true })
      .click();
    await expect(page.getByRole("button", { name: "Review apply", exact: true })).toBeEnabled();
    assert.deepEqual(failures, []);
    record(
      "a held real accepted Apply result returning 404 ends with unknown outcome, no Saved/Retry and releases the queued Settings write",
    );
  } finally {
    clearTimeout(timeout);
    release();
    await page.unroute(source, missing);
    await page.unroute(source + "/apply", post);
    await control("worker-hold", { release: true });
  }
}
