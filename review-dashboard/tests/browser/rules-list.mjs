/** The Rules list: a table with sortable headings above 1100 px, and cards with two selects below. */
const isTable = (page) => page.viewportSize().width > 1100;
const heading = (page, name) => page.getByRole("columnheader", { name, exact: true });
const select = (page, name) => page.getByRole("combobox", { name, exact: true });
const KEYS = { Name: "name", Amount: "amount", "Next due": "due", "Last paid": "paid" };
const column = (label) => (label === "Name" ? "Rule" : label);

/** One rule, as a table row or a card. */
export const ruleRow = (page, name) => page.getByRole("rowgroup", { name, exact: true });

export async function expectRulesSort(page, expect, label, direction) {
  if (isTable(page))
    await expect(heading(page, column(label))).toHaveAttribute("aria-sort", direction);
  else {
    await expect(select(page, "Sort rules")).toHaveValue(KEYS[label]);
    await expect(select(page, "Order")).toHaveValue(direction === "descending" ? "desc" : "asc");
  }
}

export async function sortRulesBy(page, expect, label, direction) {
  if (isTable(page)) {
    const cell = heading(page, column(label));
    await cell.getByRole("button", { name: label === "Name" ? "Rule" : label }).click();
    await expect(cell).not.toHaveAttribute("aria-sort", "none");
    if ((await cell.getAttribute("aria-sort")) !== direction)
      await cell.getByRole("button", { name: label === "Name" ? "Rule" : label }).click();
  } else {
    await select(page, "Sort rules").selectOption(KEYS[label]);
    await select(page, "Order").selectOption(direction === "descending" ? "desc" : "asc");
  }
  await expectRulesSort(page, expect, label, direction);
}

/** The headings: keyboard sorting, column widths, and the same list as cards on a phone. */
export async function checkRulesTable({ page, expect, reload, overflow, record }) {
  const size = page.viewportSize();
  const due = heading(page, "Next due"),
    paid = heading(page, "Last paid");
  await expect(due).toHaveAttribute("aria-sort", "ascending");
  await due.getByRole("button", { name: "Next due" }).focus();
  await page.keyboard.press("Enter");
  await expect(due).toHaveAttribute("aria-sort", "descending");
  await paid.getByRole("button", { name: "Last paid" }).focus();
  await page.keyboard.press("Space");
  await expect(paid).toHaveAttribute("aria-sort", "descending");
  await expect(due).toHaveAttribute("aria-sort", "none");
  const grip = page.getByRole("separator", { name: /Schedule/ });
  const width = async () => (await heading(page, "Schedule").boundingBox()).width;
  const before = await width();
  await grip.focus();
  await page.keyboard.press("ArrowRight");
  await expect.poll(width).toBeGreaterThan(before);
  await reload();
  await expect(paid).toHaveAttribute("aria-sort", "descending");
  await expect.poll(width).toBeGreaterThan(before);
  await overflow("Rules table");
  // A phone shows the same rules as cards, in the same order.
  const names = () => page.locator(".rules-list h2").allTextContents();
  const order = await names();
  await page.setViewportSize({ width: 412, height: 915 });
  await expect(paid).toBeHidden();
  await expectRulesSort(page, expect, "Last paid", "descending");
  await expect.poll(names).toEqual(order);
  await overflow("Rules cards");
  await page.setViewportSize(size);
  await sortRulesBy(page, expect, "Next due", "ascending");
  record(
    "Rules table sorts from its headings with a keyboard, keeps column widths and is cards on a phone",
  );
}
