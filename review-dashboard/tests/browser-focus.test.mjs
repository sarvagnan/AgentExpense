import "./test-isolation.mjs";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { test } from "node:test";

test("the browser runner rejects a misspelt focus before loading the browser", () => {
  const focus = "direct-states";
  const result = spawnSync(process.execPath, ["review-dashboard/tests/browser/run.mjs"], {
    cwd: new URL("../../", import.meta.url),
    encoding: "utf8",
    env: { ...process.env, BROWSER_FOCUS: focus, ENGINES: "not-an-engine" },
  });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /Unknown BROWSER_FOCUS "direct-states"/);
});

test("every focus implemented by the browser suites is accepted", async () => {
  const { readFile } = await import("node:fs/promises");
  const { validateBrowserFocus } = await import("./browser/suites.mjs");
  const source = await readFile(new URL("./browser/suites.mjs", import.meta.url), "utf8");
  const comparisons = [
    ...source.matchAll(/process\.env\.BROWSER_FOCUS\s*(?:===|!==)\s*"([^"]+)"/g),
  ];
  const groups = [
    ...source.matchAll(
      /\[((?:\s*"[^"]+"\s*,?)+)\]\.includes\(\s*process\.env\.BROWSER_FOCUS[,]?\s*\)/g,
    ),
  ];
  const selectors = new Set([
    ...comparisons.map((match) => match[1]),
    ...groups.flatMap((group) => [...group[1].matchAll(/"([^"]+)"/g)].map((match) => match[1])),
  ]);
  assert.ok(selectors.has("workflows") && selectors.has("attachments"));
  for (const selector of selectors)
    assert.doesNotThrow(() => validateBrowserFocus(selector), selector);
  const supported = source.match(/const supported = \[([\s\S]*?)\];/);
  assert.ok(supported);
  assert.deepEqual(
    new Set([...supported[1].matchAll(/"([^"]+)"/g)].map((match) => match[1])),
    selectors,
  );
});
