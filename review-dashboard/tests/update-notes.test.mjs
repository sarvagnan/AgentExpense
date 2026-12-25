import assert from "node:assert/strict";
import { test } from "node:test";
import { hookHarness, stubImports } from "./hook-harness.mjs";

test("release notes keep headings, wrapped items and numbered steps", () => {
  const file = "../app/live/update-notice.tsx";
  const { exports } = hookHarness(file, {
    ...stubImports(file),
    "react/jsx-runtime": {},
  });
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
