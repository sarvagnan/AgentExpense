import assert from "node:assert/strict";

/** The save bar of a usual payment, fixed or varying, at phone sizes. `steps` has the words to
 * type and, in order, what the bar asks for and the control its text leads to. */
export async function checkUsualBar({ page, expect, overflow, steps, submit }) {
  const words = page.locator("#expense-words"),
    bar = page.locator(".add-savebar"),
    guess = page.getByRole("complementary", { name: "Usual payment" }),
    viewport = page.viewportSize();
  const inView = (locator) =>
    locator.evaluate((node) => {
      const box = node.getBoundingClientRect(),
        hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
      return box.top >= 0 && box.bottom <= innerHeight && node.contains(hit);
    });
  for (const size of [
    { width: 412, height: 915 },
    { width: 390, height: 844 },
    { width: 320, height: 640 },
  ]) {
    await page.setViewportSize(size);
    for (const { text, asks, control, choose } of steps) {
      await words.fill("");
      await expect(guess).toHaveCount(0);
      await page.evaluate(() => scrollTo(0, 0));
      const top = (await words.boundingBox()).y;
      await words.pressSequentially(text);
      // Typing moves neither the words nor the page, whatever is missing.
      if (asks) await expect(bar.locator("strong")).toHaveText(asks);
      else await expect(submit).toBeEnabled();
      assert.equal((await words.boundingBox()).y, top, `The words stay put at ${size.width} px`);
      assert.equal(await page.evaluate(() => scrollY), 0);
      if (asks) {
        await expect(submit).toBeDisabled();
        await bar.getByRole("button", { name: new RegExp("^" + asks) }).click();
        await expect(control).toBeFocused();
        assert.ok(await control.evaluate((node) => node.matches(":focus-visible")), "Shows focus");
        assert.ok(await inView(control), `“${asks}” shows its control at ${size.width} px`);
        assert.equal(await words.inputValue(), text);
        await choose?.();
      }
      if (!asks || choose) {
        await expect(submit).toBeEnabled();
        await expect(bar.getByRole("button")).toHaveCount(1);
        assert.ok(await inView(submit), `The action is in view at ${size.width} px`);
      }
      await overflow(`usual payment at ${size.width} px`);
    }
  }
  // Enter still starts a new line; it never adds the payment.
  await words.press("Enter");
  await expect(words).toHaveValue(steps.at(-1).text + "\n");
  await page.setViewportSize(viewport);
}
