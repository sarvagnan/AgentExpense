import "./test-isolation.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import { deferred, hookHarness } from "./hook-harness.mjs";

const base = "https://example.test/expenses/";
const statement = "bills/CardStatement-1.pdf";
const response = (available, status = 204) =>
  new Response(null, {
    status,
    headers: { "Cache-Control": "private, no-store", "X-Evidence-Available": available },
  });

function evidence(t) {
  const calls = [];
  // Exercise one ReviewEvidence per decision, exposing each link or its missing label.
  function jsx(type, props) {
    if (typeof type === "function") return type(props);
    if (type === "a") return props.href;
    if (type === "fragment") return props.children.at(-1);
    return props.children;
  }
  const h = hookHarness(
    "../app/review/weekly-history.tsx",
    {
      "../live/api": {},
      "../date-time": {},
      "../ui": { evidenceKind: () => "Statement", EvidenceName: "name" },
      "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
    },
    {
      URL,
      location: { href: base },
      fetch(url, options) {
        const request = deferred();
        calls.push({ url: url.href, ...options, ...request });
        return request.promise;
      },
    },
  );
  t.after(h.close);
  const render = (links) =>
    h.render(({ ReviewEvidence }) =>
      links.map((href) => ReviewEvidence({ files: [{ path: statement, href }] })[0]),
    );
  return { h, calls, render };
}

test("slow statement checks share only matching pending HEADs and retain page links", async (t) => {
  const { h, calls, render } = evidence(t);
  const links = Array.from(
    { length: 200 },
    (_, i) => `${i % 2 ? base : ""}${statement}?copy=${i % 4}#page=${i + 1}`,
  );
  assert.deepEqual(render(links), links);
  await h.advance(10_000);
  render([...links, base + statement + "?copy=0#page=201"]);
  assert.equal(calls.length, 4);
  for (const [i, call] of calls.entries()) {
    assert.equal(call.url, base + statement + "?copy=" + i + "&availability=1");
    assert.equal(call.method, "HEAD");
    assert.equal(call.credentials, "same-origin");
    assert.equal(call.cache, "no-store");
    call.resolve(response(i ? "yes" : "no"));
  }
  await h.settle();
  for (const [i, link] of h.current.entries()) {
    if (i % 4) assert.equal(link, links[i]);
    else assert.match(link, /Evidence unavailable/);
  }

  h.close();
  render(Array.from({ length: 72 }, (_, i) => `bills/${i}.pdf`));
  assert.equal(calls.length, 4 + 72);
});

test("an interrupted check leaves links usable and each settled result expires", async (t) => {
  const { h, calls, render } = evidence(t);
  const links = [statement, statement + "#page=2"];
  render(links);
  calls[0].reject(new TypeError("offline"));
  await h.settle();
  assert.deepEqual(h.current, links);
  render([...links, statement + "#page=3"]);
  assert.equal(calls.length, 2, "retry even while the original links remain mounted");
  calls[1].resolve(response("no"));
  await h.settle();
  assert.match(h.current[2], /Evidence unavailable/);
  render([...links, statement + "#page=3", statement + "#page=4"]);
  assert.equal(calls.length, 3, "a completed check is never reused");
  calls[2].resolve(response("yes"));
  await h.settle();
  assert.equal(h.current[3], statement + "#page=4");
  for (const status of [403, 404, 410, 204]) {
    h.close();
    const count = calls.length;
    render(links);
    assert.equal(calls.length, count + 1);
    calls.at(-1).resolve(response("yes", status));
    await h.settle();
    if (status === 204) assert.deepEqual(h.current, links);
    else for (const label of h.current) assert.match(label, /Evidence unavailable/);
  }
});

test("only the last cleanup aborts, and a late completion cannot erase a StrictMode restart", async (t) => {
  const { h, calls, render } = evidence(t);
  const links = [statement, statement + "#page=2"];
  render(links);
  render(["other.pdf", links[1]]);
  assert.equal(calls[0].signal.aborted, false);
  calls[0].resolve(response("no"));
  await h.settle();
  assert.equal(h.current[0], "other.pdf");
  assert.match(h.current[1], /Evidence unavailable/);
  h.close();
  assert.equal(calls[1].signal.aborted, true);

  // StrictMode repeats setup immediately after cleanup, before abort settles.
  render(links);
  h.close();
  assert.equal(calls[2].signal.aborted, true);
  render(links);
  calls[2].resolve(response("no"));
  await h.settle();
  assert.deepEqual(h.current, links);
  render([...links, statement + "#page=3"]);
  assert.equal(calls.length, 4);
  assert.equal(calls[3].signal.aborted, false);
  calls[3].resolve(response("no"));
  await h.settle();
  for (const label of h.current) assert.match(label, /Evidence unavailable/);
});
