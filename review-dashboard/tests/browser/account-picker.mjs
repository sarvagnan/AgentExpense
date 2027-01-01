/** Choose by identity so a fixture can use any account label. */
export async function chooseAccount(field, path) {
  await field.fill(path);
  await field
    .locator("..")
    .locator(`[role="option"][data-account=${JSON.stringify(path)}]`)
    .click();
}

/** Create an account from the picker, by keyboard. "Use this category" is the consent. */
export async function createAccount(field, path) {
  await field.fill(path);
  await field.press("End");
  await field.press("Enter");
  const picker = field.locator("..");
  await picker.getByRole("button", { name: /^Use this (category|account)$/ }).click();
}

/**
 * Text that names no account is never dropped: leaving the field by Tab keeps it and says what to
 * do, and Save stops there. Escape and an empty field both go back to the saved account.
 */
export async function checkUnsettledText({ field, expect, save, overflow }) {
  const label = await field.inputValue(),
    path = await field.getAttribute("title");
  const typed = "Zinnia nowhere";
  const kept = async () => {
    await expect(field).toHaveValue(typed);
    await expect(field).toHaveAttribute("aria-invalid", "true");
    await expect(field).toHaveAccessibleDescription(/from the list/);
  };
  const back = async () => {
    await expect(field).toHaveValue(label);
    await expect(field).toHaveAttribute("title", path);
    await expect(field).not.toHaveAttribute("aria-invalid", "true");
  };
  await field.fill(typed);
  await field.press("Tab");
  await expect(field).not.toBeFocused();
  await kept();
  await overflow?.("account text that names nothing");
  if (save) {
    await save.click();
    await expect(field).toBeFocused();
    await kept();
  }
  await field.press("Escape");
  await back();
  // Straight to Save, with the list still open.
  await field.fill(typed);
  if (save) {
    await save.click();
    await expect(field).toBeFocused();
  } else await field.press("Tab");
  await kept();
  await field.fill("");
  await field.press("Tab");
  await back();
}

/** A full path, in any case, is a choice once the person leaves the field. */
export async function typeFullPath({ field, expect, path }) {
  await field.fill(path.toLowerCase());
  await field.press("Tab");
  await expect(field).toHaveAttribute("title", path);
  await expect(field).not.toHaveAttribute("aria-invalid", "true");
}
