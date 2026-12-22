// Playwright's Firefox can miss the end of a fetch the page aborts as it starts, so its
// "networkidle" then never comes. The server answers every save-progress request within
// 25 s (save_progress.py), so one that is still open after that is only a lost event.
const PROGRESS_HOLD_MS = 25000;
const open = new WeakMap();

export function trackRequests(page) {
  const requests = new Map();
  open.set(page, requests);
  page.on("request", (request) => {
    // A new document ends the previous one's requests.
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) requests.clear();
    requests.set(request, performance.now());
  });
  for (const event of ["requestfinished", "requestfailed"])
    page.on(event, (request) => requests.delete(request));
}

export async function networkIdle(page) {
  try {
    await page.waitForLoadState("networkidle");
  } catch (error) {
    const left = [...(open.get(page) ?? [])];
    const lost = ([request, started]) =>
      request.url().includes("/api/save-progress?") &&
      performance.now() - started > PROGRESS_HOLD_MS;
    if (!left.length || !left.every(lost)) throw error;
    console.log("Ignored a cancelled save-progress request whose end Playwright missed");
  }
}

// Just after a save the rules list may still be the previous one, marked fresh: false.
export async function freshRules(expect, get) {
  let list;
  await expect
    .poll(async () => (list = await get("rules")).fresh ?? true, { timeout: 30000 })
    .toBe(true);
  return list;
}
