import assert from "node:assert/strict";
import { test } from "node:test";
import { hookHarness } from "./hook-harness.mjs";

const { lineChanges } = hookHarness("../app/line-diff.ts", {}).exports;
const read = (before, after) =>
  Array.from(lineChanges(before, after), (c) => `${c.kind[0]}${c.line} ${c.text}`);

test("a text comparison lists only the lines that differ, with their numbers", () => {
  assert.deepEqual(read("a\nb\nc", "a\nb\nc"), []);
  assert.deepEqual(read("a\nb\nc\nd\ne", "a\nB\nc\nd\nx\ne"), ["r2 b", "a2 B", "a5 x"]);
  assert.deepEqual(read("a\nb", "b"), ["r1 a"]);
  assert.deepEqual(read("", "a"), ["r1 ", "a1 a"]);
});

test("equal matches prefer removal even when repeated lines move beyond the first band", () => {
  const a = "a\n".repeat(5),
    b = "b\n".repeat(5);
  assert.deepEqual(read(`head\n${a}${b}tail`, `head\n${b}${a}tail`), [
    "r2 a",
    "r3 a",
    "r4 a",
    "r5 a",
    "r6 a",
    "a7 a",
    "a8 a",
    "a9 a",
    "a10 a",
    "a11 a",
  ]);
});

test("distant edits in a rules file at the character limit keep their own line numbers", () => {
  const middle = "Tag outings as a picnic.\n".repeat(3999);
  const before = `## Rules for entries\na\n${middle}b\n`;
  const after = `## Rules for entries\n${middle}x\ny\n`;
  assert.equal(before.length, 100000);
  assert.equal(after.length, 100000);
  assert.deepEqual(read(before, after), ["r2 a", "r4002 b", "a4001 x", "a4002 y"]);
});
