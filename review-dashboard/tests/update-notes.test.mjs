import assert from "node:assert/strict";
import { test } from "node:test";
import { hookHarness, stubImports } from "./hook-harness.mjs";

const file = "../app/live/update-notice.tsx";
const { exports } = hookHarness(file, { ...stubImports(file), "react/jsx-runtime": {} });

test("the update message says where the installation stands", () => {
  const done = { action: "install", state: "done", to: "0.5.0" };
  const restarted = { action: "restart", state: "done" };
  const failed = { action: "install", state: "failed", to: "0.6.0", restored: true };
  const latest = "You are on the latest version (0.5.0).";
  const offer = "AgentExpense 0.6.0 is available. You have 0.5.0.";
  const unknown = "You have AgentExpense 0.5.0. Check whether it is the latest version.";
  for (const [status, followed, text] of [
    [{ run: null }, false, unknown],
    [{ checkedAt: "2026-12-30T00:00:00Z" }, false, latest],
    [{ checkedAt: "2026-12-30T00:00:00Z", failed: true }, false, unknown],
    [{ run: { action: "check", state: "current" } }, false, latest],
    [{ run: done }, false, latest],
    [{ run: done }, true, "Updated to 0.5.0. " + latest],
    [{ run: done, latest: "0.6.0" }, false, offer],
    [{ run: restarted }, true, "The server restarted."],
    [{ run: restarted }, false, unknown],
    [{ run: failed }, false, "The update to 0.6.0 didn’t go through. You still have 0.5.0."],
  ])
    assert.equal(exports.updateMessage({ current: "0.5.0", ...status }, followed), text);
});

test("release notes keep headings, wrapped items and numbered steps", () => {
  const notes = [
    "## [0.5.0] - 2026-12-26",
    "",
    "### Added",
    "",
    "- **Update** from the page,",
    "  with `make update` behind it.",
    "- Second.",
    "",
    "### Upgrade notes",
    "",
    "1. Run it",
    "   once.",
    "A closing line.",
  ].join("\n");
  assert.deepEqual(
    Array.from(exports.changelogBlocks(notes), ({ kind, text }) => ({ kind, text })),
    [
      { kind: "version", text: "0.5.0 - 2026-12-26" },
      { kind: "heading", text: "Added" },
      { kind: "item", text: "Update from the page, with make update behind it." },
      { kind: "item", text: "Second." },
      { kind: "heading", text: "Upgrade notes" },
      { kind: "text", text: "1. Run it once. A closing line." },
    ],
  );
});
