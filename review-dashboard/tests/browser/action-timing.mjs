// Install only for timed cases. Event Timing is an input-to-paint estimate, so
// accept it only when the observed UI changed in that input's frame.
function installObserver() {
  let active;
  const events = [];
  const supported = PerformanceObserver.supportedEntryTypes.includes("event");
  if (supported)
    new PerformanceObserver((list) => events.push(...list.getEntries())).observe({
      type: "event",
      durationThreshold: 16,
    });

  function visible(node) {
    if (!node?.isConnected) return false;
    const box = node.getBoundingClientRect();
    return (
      box.width > 0 &&
      box.height > 0 &&
      box.bottom > 0 &&
      box.right > 0 &&
      box.top < innerHeight &&
      box.left < innerWidth &&
      getComputedStyle(node).visibility === "visible"
    );
  }

  for (const name of ["click", "input", "keydown"]) {
    addEventListener(
      name,
      (event) => {
        if (active?.event !== name || !event.composedPath().includes(active.target)) return;
        if (active.start !== undefined) return;
        active.start = event.timeStamp;
        const sample = active;
        function inspect() {
          if (sample !== active) return;
          if (sample.snapshot() === sample.before) requestAnimationFrame(inspect);
          else {
            const frame = performance.now();
            requestAnimationFrame(() => (sample.frame = frame));
          }
        }
        requestAnimationFrame(inspect);
      },
      true,
    );
  }
  let navigationFrame;
  function inspectNavigation(frame) {
    if (visible(document.querySelector(".content h1, .loading-state")))
      requestAnimationFrame(() => (navigationFrame = frame));
    else requestAnimationFrame(inspectNavigation);
  }
  requestAnimationFrame(inspectNavigation);

  window.actionTiming = {
    arm(target, { event, watch }) {
      events.length = 0;
      const snapshot = () =>
        JSON.stringify([
          visible(target)
            ? [
                target.value,
                target.disabled,
                target.checked,
                target.textContent,
                target.getAttribute("aria-expanded"),
                target.getAttribute("aria-current"),
              ]
            : null,
          ...watch.map((selector) =>
            Array.from(document.querySelectorAll(selector))
              .filter(visible)
              .map((node) => [node.textContent, node.getAttribute("data-action-state")]),
          ),
        ]);
      active = { target, event, before: snapshot(), snapshot };
    },
    read(navigation, finished) {
      if (navigation) {
        const paint = performance.getEntriesByName("first-contentful-paint")[0]?.startTime;
        return {
          visibleMs: paint ?? navigationFrame ?? null,
          completionMs: finished,
          source: paint === undefined ? "animation-frame" : "first-contentful-paint",
        };
      }
      const sample = active;
      active = undefined;
      if (sample?.start === undefined) return { visibleMs: null };
      const matching = events.find(
        (entry) =>
          entry.name === sample.event &&
          entry.interactionId &&
          Math.abs(entry.startTime - sample.start) <= 1 &&
          entry.startTime + entry.duration >= sample.frame - 8 &&
          entry.startTime + entry.duration <= sample.frame + 24,
      );
      return {
        completionMs: finished === null ? null : Math.max(0, finished - sample.start),
        visibleMs:
          matching?.duration ??
          (sample.frame === undefined ? null : Math.max(0, sample.frame - sample.start)),
        source: matching ? "event-timing" : "animation-frame",
      };
    },
  };
}

export async function actionTimer(page, context) {
  const enabled = process.env.BROWSER_TIMING === "1";
  const samples = [];
  if (enabled) await page.addInitScript(installObserver);
  const round = (value) => (value == null ? null : Math.round(value * 10) / 10);
  async function measure(
    name,
    { target, event = "click", watch = [], navigation = false } = {},
    action,
    complete,
  ) {
    let armed = navigation;
    let completed = false;
    try {
      if (enabled && target) {
        if (event !== "input" || (await target.isVisible())) await target.scrollIntoViewIfNeeded();
        await target.evaluate((node, options) => window.actionTiming.arm(node, options), {
          event,
          watch,
        });
        armed = true;
      }
      await action();
      await complete();
      completed = true;
    } finally {
      if (enabled) {
        const result = armed
          ? await page
              .evaluate(
                ({ isNavigation, succeeded }) => {
                  // Capture the assertion checkpoint on the same monotonic clock
                  // as the input, before waiting for the paint observer to finish.
                  const finished = succeeded ? performance.now() : null;
                  return new Promise((resolve) =>
                    requestAnimationFrame(() =>
                      requestAnimationFrame(() =>
                        resolve(window.actionTiming?.read(isNavigation, finished)),
                      ),
                    ),
                  );
                },
                { isNavigation: navigation, succeeded: completed },
              )
              .catch(() => null)
          : null;
        const sample = {
          ...context,
          action: name,
          visible_ms: round(result?.visibleMs),
          completion_ms: round(result?.completionMs),
          source: result?.source,
          completed,
        };
        samples.push(sample);
        console.log("ACTION_TIMING " + JSON.stringify(sample));
      }
    }
  }
  return {
    measure,
    summary() {
      if (enabled)
        console.log(
          "ACTION_TIMING_SUMMARY " +
            JSON.stringify({
              ...context,
              visible: [...samples]
                .sort((a, b) => (b.visible_ms ?? -1) - (a.visible_ms ?? -1))
                .map(({ action, visible_ms }) => [action, visible_ms]),
              completion: [...samples]
                .sort((a, b) => (b.completion_ms ?? -1) - (a.completion_ms ?? -1))
                .map(({ action, completion_ms }) => [action, completion_ms]),
            }),
        );
    },
  };
}
