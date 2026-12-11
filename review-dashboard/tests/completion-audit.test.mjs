import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { hookHarness } from "./hook-harness.mjs";

test("Committed page handlers are scoped, current, once per job and removed on unmount", async () => {
  const h = hookHarness("../app/live/write-completion.ts");
  let calls = [];
  let scope = "first";
  const render = (m) =>
    m.useWriteCompletion(
      (w) => w.path === scope,
      (w) => calls.push(scope + ":" + w.id),
    );
  h.render(render);
  const send = (path, id) =>
    h.events.dispatchEvent(
      new CustomEvent("direct-write-saved", { detail: { id, path, body: "{}", result: {} } }),
    );
  send("other", "x");
  assert.equal(calls.length, 0);
  send("first", "one");
  send("first", "one");
  assert.deepEqual(calls, ["first:one"]);
  scope = "next";
  h.render();
  send("first", "two");
  send("next", "three");
  assert.deepEqual(calls, ["first:one", "next:three"]);
  h.close();
  send("next", "four");
  assert.equal(calls.length, 2);
});
test("Committed error cleanup preserves an unrelated read or newer validation reason", () => {
  const h = hookHarness("../app/live/write-completion.ts"),
    clear = h.exports.clearCommittedError,
    write = { path: "settings/name", body: "{}", previousReason: "Old refused save" };
  assert.equal(clear("Could not save. Old refused save", write), "");
  assert.equal(clear("Newer validation reason", write), "Newer validation reason");
  assert.equal(clear("Read failed", { ...write, previousReason: "" }), "Read failed");
  h.close();
});
