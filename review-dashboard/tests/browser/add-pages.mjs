// Add in two open tabs, a usual payment that clears at acceptance, and income by hand.
import assert from "node:assert/strict";
import { chooseAccount } from "./account-picker.mjs";
import { expectInjectedHttp } from "./expected-errors.mjs";
import { hold } from "./held.mjs";
import { apiGet, fixtureFile, waitDraft } from "./idle.mjs";

export async function runAddPages(tools) {
  const { page, base, persona, expect, control, go, refresh, overflow, snap, record } = tools;
  const get = apiGet(base),
    reset = async () => {
      await tools.quiesce();
      await control("reset-workflows", {});
      await tools.resetDrafts({ persona, empty: true });
      await control("gate", { state: "ready" });
    };
  const words = (tab) => tab.locator("#expense-words"),
    send = (tab) => tab.getByRole("button", { name: "Continue", exact: true }),
    texts = async () => (await get("drafts?include_added=true")).map((d) => d.text).sort();
  await reset();
  await control("scenario", { mode: "ready" });
  await go("add/");
  await words(page).fill("Ginger tea 20");
  await expect.poll(texts).toEqual(["Ginger tea 20"]);
  const other = await page.context().newPage();
  try {
    await other.goto(base + "add/");
    // An unfinished item still opens in a second tab.
    await expect(words(other)).toHaveValue("Ginger tea 20");
    await words(other).fill("Notebooks 900");
    await expect.poll(texts).toEqual(["Notebooks 900"]);
    // The first tab's next save is refused, because the other tab changed the item.
    const [shared] = await get("drafts");
    expectInjectedHttp(page, base + "api/drafts/" + shared.id, 409);
    await words(page).fill("Ginger tea 25");
    await expect(page.locator(".add-savebar")).toContainText("now a separate item");
    await expect.poll(texts).toEqual(["Ginger tea 25", "Notebooks 900"]);
    await overflow("separate item notice");
    await snap("add-pages-separate");
    await other.getByLabel("Upload files", { exact: true }).setInputFiles({
      name: "Fictional-receipt.png",
      mimeType: "image/png",
      buffer: await fixtureFile(base, "receipt"),
    });
    await expect(other.locator(".attachments .attachment-name")).toHaveCount(1);
    for (const tab of [page, other]) {
      await expect(send(tab)).toBeEnabled();
      await send(tab).click();
      await expect(words(tab)).toHaveValue("");
    }
    const sent = await get("drafts?include_added=true");
    assert.deepEqual(sent.map((d) => [d.text, d.files.length]).sort(), [
      ["Ginger tea 25", 0],
      ["Notebooks 900", 1],
    ]);
    assert.ok(sent.every((d) => d.state !== "editing"));
  } finally {
    await other.close();
  }
  record("Two Add tabs keep their own words and files, and both items reach Queue");

  await reset();
  const { rules, currency } = await control("rules", {});
  await go("add/");
  const usual = page.getByRole("complementary", { name: "Usual payment" }),
    addUsual = page.getByRole("button", { name: "Add as usual", exact: true });
  await words(page).fill("Birch rent 100 " + currency);
  await usual
    .getByLabel("Payment date")
    .fill(rules.find((rule) => rule.description === "Birch rent").date);
  await expect(addUsual).toBeEnabled();
  // The result stays away: only the server's acceptance can clear the words.
  const progress = await hold(page, base + "api/save-progress*", { method: "GET" });
  try {
    await page.evaluate(() => {
      window.rowWords = [];
      new MutationObserver(() => {
        const row = document.querySelector(".just-added-row")?.textContent;
        if (row && row !== window.rowWords.at(-1)) window.rowWords.push(row);
      }).observe(document.body, { childList: true, subtree: true, characterData: true });
    });
    await addUsual.click();
    await expect(words(page)).toHaveValue("");
    // A quick save may be over before the row is first read. No agent works on it at any time.
    await expect(page.locator(".just-added-row").first()).toContainText(
      /It is being saved\.|Usual payment saved/,
    );
    const rowWords = await page.evaluate(() => window.rowWords);
    assert.ok(
      rowWords.length && rowWords.every((text) => !/agent/i.test(text)),
      rowWords.join("\n"),
    );
    await words(page).fill("Thali lunch 14");
    await snap("add-pages-usual-accepted");
  } finally {
    await progress.release();
  }
  const payment = (await get("drafts?include_added=true")).find((d) => d.text.startsWith("Birch"));
  await waitDraft(expect, get, payment.id, "added");
  await expect(words(page)).toHaveValue("Thali lunch 14");
  record("Add as usual clears Add at acceptance, and the next words stay when it is saved");

  await reset();
  await control("finish", {});
  const accounts = (await tools.stage.json("data/accounts.json")).accounts,
    income = Object.keys(accounts).find((name) => name.startsWith("Income:")),
    expense = Object.keys(accounts).find((name) => name.startsWith("Expenses:"));
  await go("add/");
  const response = await page.request.post(base + "api/drafts", {
    data: {
      text: "Office pay 500",
      pieces: { pattern: "new", fields: { amount: { value: "500", source: "typed" } } },
    },
  });
  const { id } = await response.json();
  await page.request.post(base + `api/drafts/${id}/save`, { data: {} });
  await go("queue/?draft=" + id);
  await refresh();
  await page.getByRole("button", { name: "Finish it yourself", exact: true }).click();
  const form = page.getByRole("article", { name: "Finish it yourself", exact: true }),
    category = form.getByRole("combobox", { name: "Category", exact: true }),
    paidFrom = form.getByRole("combobox", { name: "Paid from", exact: true }),
    paidInto = form.getByRole("combobox", { name: "Paid into", exact: true });
  await expect(paidFrom).toBeVisible();
  if (income) {
    await chooseAccount(category, income);
    await expect(paidInto).toBeVisible();
    await expect(form.getByLabel("Amount", { exact: true })).toHaveValue("500");
    await snap("add-pages-income");
    await chooseAccount(category, expense);
    await expect(paidFrom).toBeVisible();
    await chooseAccount(category, income);
    await form.getByRole("button", { name: "Show all postings", exact: true }).click();
    const amounts = form.locator(".hand-posting").getByLabel("Amount", { exact: true });
    await expect(amounts.first()).toHaveValue("-500");
    // In the full form the amounts are the owner's.
    const first = form.getByRole("group", { name: "Posting 1", exact: true });
    await chooseAccount(first.getByRole("combobox", { name: "Account", exact: true }), expense);
    await expect(first.getByLabel("Amount", { exact: true })).toHaveValue("-500");
    record("Finish it yourself turns to money in with an Income category, only in the short form");
  }

  // Queue's subtitle changes after Apply. The page below it must not move.
  const height = () =>
    page.locator(".page-heading p").evaluate((node) => {
      const own = node.getBoundingClientRect().height,
        line = Number.parseFloat(getComputedStyle(node).lineHeight),
        said = node.textContent;
      node.textContent = "Expenses and statements the agent is helping with.";
      const longest = node.getBoundingClientRect().height;
      node.textContent = "1 needs your attention";
      const shortest = node.getBoundingClientRect().height;
      node.textContent = said;
      const range = document.createRange();
      node.textContent = "Expenses and statements the agent is helping with.";
      range.selectNodeContents(node);
      const lines = Math.round(range.getBoundingClientRect().height / line);
      node.textContent = said;
      return { own, longest, shortest, lines, line };
    });
  await go("queue/");
  const measured = await height();
  if (tools.width < 760) {
    assert.equal(measured.shortest, measured.longest, JSON.stringify(measured));
    assert.equal(measured.own, measured.longest);
    assert.ok(measured.own < (measured.lines + 0.5) * measured.line, JSON.stringify(measured));
  }
  await snap("add-pages-queue-subtitle");
  record("Queue's subtitle keeps one height, with no empty line");
  await reset();
  await control("finish", { clear: true });
}
