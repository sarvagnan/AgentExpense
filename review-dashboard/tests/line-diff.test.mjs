import assert from "node:assert/strict";
import { test } from "node:test";
import { hookHarness } from "./hook-harness.mjs";

test("a text comparison lists only the lines that differ, with their numbers", () => {
  const { lineChanges } = hookHarness("../app/line-diff.ts", {}).exports;
  const read = (before, after) =>
    Array.from(lineChanges(before, after), (c) => `${c.kind[0]}${c.line} ${c.text}`);
  assert.deepEqual(read("a\nb\nc", "a\nb\nc"), []);
  assert.deepEqual(read("a\nb\nc\nd\ne", "a\nB\nc\nd\nx\ne"), ["r2 b", "a2 B", "a5 x"]);
  assert.deepEqual(read("a\nb", "b"), ["r1 a"]);
  assert.deepEqual(read("", "a"), ["r1 ", "a1 a"]);
});
