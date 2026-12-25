import "./test-isolation.mjs";
import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createTestServer } from "./test-isolation.mjs";

test("shared agent notices show selected login, identity, API setup and isolation opt-in", async () => {
  const server = await createTestServer({
    server: { middlewareMode: true, hmr: false, ws: false },
    appType: "custom",
  });
  try {
    const { AgentNotice, agentBlocked, agentIdentity, agentProgram } = await server.ssrLoadModule(
      "/app/live/agent-status.tsx",
    );
    const render = (status, settings = false) =>
      renderToStaticMarkup(
        createElement(AgentNotice, { status, place: settings ? "settings" : "queue" }),
      );
    for (const id of ["codex", "claude", "pi", "opencode"]) {
      const status = {
        state: "signed out",
        reason: null,
        adapter: { id, display_name: id, pinned_version: "fixture", isolation: id !== "opencode" },
        model: "fixture-model",
        effort: "high",
        login_command: "make agent-login" + (id === "codex" ? "" : " ADAPTER=" + id),
      };
      const html = render(status);
      // Codex and Claude Code sign in on the page; the others need a terminal.
      const here = ["codex", "claude"].includes(id);
      assert.equal(html.includes(`Sign in to ${id}</button>`), here, html);
      assert.equal(html.includes("<code>" + status.login_command), !here, html);
      assert.equal(agentBlocked(status), true);
      const ready = render(
        {
          ...status,
          state: "ready",
          isolation_warning:
            id === "opencode"
              ? "Full agent isolation is not enforced; machine opt-in is enabled."
              : null,
        },
        true,
      );
      // Settings shows the identity beside its Agent status heading; the notice itself shows the state.
      assert.equal(agentIdentity(status), `${id} · fixture-model · high`);
      assert.ok(ready.includes("Ready"));
      // Every screen uses the same title.
      assert.ok(html.includes("The agent isn’t signed in."));
      for (const place of ["add", "settings"])
        assert.ok(
          renderToStaticMarkup(createElement(AgentNotice, { status, place })).includes(
            "The agent isn’t signed in.",
          ),
        );
      if (id === "opencode") assert.ok(ready.includes("machine opt-in is enabled"));
    }
    // The installed program: untested versions are named, and a missing one says how to install it.
    const adapter = { id: "claude", display_name: "Claude Code", version: "9.9.9", tested: false };
    const failed = { state: "paused", reason: "Claude Code 9.9.9 did not pass.", adapter };
    assert.equal(agentProgram(failed), "Claude Code 9.9.9 · untested version");
    assert.equal(
      agentProgram({ ...failed, adapter: { ...adapter, tested: true } }),
      "Claude Code 9.9.9 · tested version",
    );
    assert.equal(agentProgram({ ...failed, adapter: { ...adapter, version: null } }), "");
    const pause = {
      kind: "auth",
      reason: "sign-in or self-check needed",
      resumes_at: "2030-01-01",
    };
    for (const agent_pause of [null, pause]) {
      const html = render({ ...failed, agent_pause });
      assert.ok(html.includes("Claude Code 9.9.9 did not pass the isolation check"), html);
      assert.ok(!html.includes("signed in"), html);
      const missing = render({
        ...failed,
        agent_pause,
        adapter: { ...adapter, version: null, program_problem: "Install it (fictional)." },
      });
      assert.ok(missing.includes("Claude Code can’t run."), missing);
      assert.ok(missing.includes("Install it (fictional)."), missing);
    }
    for (const id of ["openai", "anthropic"]) {
      const html = render({ state: "signed out", reason: null, adapter: { id, display_name: id } });
      assert.ok(html.includes("API key environment variable or key file"));
      assert.ok(!html.includes("<code>make agent-login"));
    }
  } finally {
    await server.close();
  }
});
