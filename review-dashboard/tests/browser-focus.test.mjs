import "./test-isolation.mjs";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { focusedSuites, validateBrowserFocus } from "./browser/suites.mjs";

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

test("the browser runner accepts its implemented and documented focuses", async () => {
  const implemented = Object.keys(focusedSuites);
  assert.ok(implemented.length, "The browser focus table must contain selectors");
  const readme = await readFile(new URL("./browser/README.md", import.meta.url), "utf8");
  const examples = [...readme.matchAll(/(?:BROWSER_FOCUS=|--focus\s+)([a-z][a-z-]*)/g)].map(
    ([, focus]) => focus,
  );
  // The README also names the two resume selectors in prose. The test-root cleanup
  // probe uses cleanup, and the browser-box guest-script test passes rules.
  const expected = new Set([
    ...implemented,
    ...examples,
    "post-add",
    "post-direct",
    "cleanup",
    "rules",
  ]);
  for (const focus of expected) assert.doesNotThrow(() => validateBrowserFocus(focus), focus);
});

test("the browser runner refuses retired focuses and invalid selectors", () => {
  for (const focus of [
    "attachments-deadlines",
    "part-c-details",
    "prepared",
    "queue-progress",
    "workflwos",
    "constructor",
  ])
    assert.throws(() => validateBrowserFocus(focus), /Unknown BROWSER_FOCUS/, focus);
});
