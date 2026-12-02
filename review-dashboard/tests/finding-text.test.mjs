import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { findingParts } from "../app/review/finding-text.ts";

const text = (value, item) =>
  findingParts(value, item)
    .map((part) => part.text)
    .join("");
const item = {
  links: [
    { id: "0123abcd".repeat(5), kind: "change", href: "/change" },
    { id: "89ab".repeat(4), kind: "entry", href: "/entry", balance_check: true },
    { id: "fedc".repeat(4), kind: "entry", href: "/other", label: "" },
  ],
};

test("an actor word before a hand change ID goes with the readable name", () => {
  assert.equal(
    text("User hand change 0123abcd moves Cedar interest from 2026-10-01 to 2026-09-30.", item),
    "Your hand change moves Cedar interest from 2026-10-01 to 2026-09-30.",
  );
  assert.equal(
    text("Then the owner's hand change 0123abcd moved it back.", item),
    "Then your hand change moved it back.",
  );
  assert.equal(text("The commit 0123abcd moved it.", item), "Your hand change moved it.");
});

test("a reference that starts a later sentence is capitalised; one inside a sentence is not", () => {
  assert.equal(
    text("Nothing else changed. fedcfedcfedcfedc is a duplicate.", item),
    "Nothing else changed. The referenced record is a duplicate.",
  );
  assert.equal(
    text("It moves 89ab89ab89ab89ab with it.", item),
    "It moves the balance check with it.",
  );
});
