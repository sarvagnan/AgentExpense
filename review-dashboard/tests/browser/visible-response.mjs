// BROWSER_TIMING=1: how long each press, click or key took to show something, from the browser's
// own Event Timing entries. A report only: slow responses never fail a suite.
const BUDGET = 100;

/** Record the interactions of every page in this context. Only Chromium reports all of them. */
export async function watchResponses(context) {
  const slowest = new Map();
  await context.exposeBinding("__visibleResponse", (_source, row) => {
    const known = slowest.get(row.key);
    // One interaction is several events (pointerdown, click); the slowest is what the person saw.
    if (!known || row.ms > known.ms) slowest.set(row.key, row);
  });
  await context.addInitScript(() => {
    if (!PerformanceObserver.supportedEntryTypes?.includes("event")) return;
    const page = crypto.randomUUID();
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (!entry.interactionId) continue;
        const control = entry.target?.closest?.("button,a,input,select,textarea,summary,[role]");
        const name = control?.getAttribute("aria-label") || control?.id || control?.textContent;
        window.__visibleResponse({
          key: page + entry.interactionId,
          ms: entry.duration,
          event: entry.name,
          route: location.pathname,
          control: (name || entry.target?.nodeName || "").trim().slice(0, 40),
        });
      }
    }).observe({ type: "event", durationThreshold: 16, buffered: true });
  });
  return () => [...slowest.values()];
}

export function responseSummary(rows) {
  if (!rows.length) return "Visible response: no interaction of 16 ms or more was recorded.";
  const times = rows.map((row) => row.ms).sort((a, b) => a - b);
  const p95 = times[Math.ceil(times.length * 0.95) - 1];
  const slow = rows.filter((row) => row.ms > BUDGET).sort((a, b) => b.ms - a.ms);
  return [
    `Visible response: ${rows.length} interactions of 16 ms or more, p95 ${p95} ms, ${slow.length} over ${BUDGET} ms.`,
    ...slow.slice(0, 20).map((row) => `  ${row.ms} ms  ${row.event}  ${row.route}  ${row.control}`),
  ].join("\n");
}
