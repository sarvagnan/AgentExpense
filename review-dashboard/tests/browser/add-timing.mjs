import { hold } from "./held.mjs";

export const holdAddResponse = (page, pattern, method = "GET") => hold(page, pattern, { method });

export async function runAddTiming({
  page,
  base,
  persona,
  expect,
  control,
  go,
  refresh,
  record,
  quiesce,
  resetDrafts,
}) {
  const reset = async () => {
    await quiesce();
    await control("reset-workflows", {});
    await resetDrafts({ persona, empty: true });
    await control("gate", { state: "ready" });
    await go("add/");
  };
  const words = page.locator("#expense-words"),
    button = page.getByRole("button", { name: "Continue", exact: true });
  await reset();
  await control("scenario", { mode: "question" });
  await words.fill("Fictional payment");
  await expect(button).toBeEnabled();
  const save = await holdAddResponse(page, base + "api/drafts/*/save", "POST");
  try {
    await button.click();
    await save.ready;
    await expect(words).toBeEnabled();
    await expect(button).toBeDisabled();
    await words.fill("Newer words during the save");
    await words.focus();
    await expect(page.locator(".add-savebar")).toContainText("Saving");
    await save.release();
    await expect(words).toBeEnabled();
    await expect(words).toHaveValue("Newer words during the save");
    await expect(words).toBeFocused();
    await words.fill("Next expense 22");
    await refresh();
    await expect(words).toHaveValue("Next expense 22");
    await expect(page.locator(".add-savebar .live-error")).toHaveCount(0);
  } finally {
    await save.release();
  }
  record(
    "Add held save keeps input editable, prevents duplicate submission, and retains newer words and focus",
  );
  await reset();
}
