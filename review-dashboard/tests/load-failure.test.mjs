import assert from "node:assert/strict";
import { test } from "node:test";
import { hookHarness, stubImports } from "./hook-harness.mjs";

test("the load failure help gives a command available in releases", () => {
  const file = "../app/main.tsx";
  const jsx = (type, props) => ({ type, props });
  let mounted;
  const h = hookHarness(
    file,
    {
      ...stubImports(file),
      "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
      "react-dom/client": { createRoot: () => ({ render: (tree) => (mounted = tree) }) },
      "./data": { loadData: async () => {} },
    },
    { document: { getElementById: () => ({}) } },
  );
  try {
    const boundary = new mounted.props.children.type({});
    boundary.state.error = "Fictional missing data";
    const screen = boundary.render();
    const markup = screen.type(screen.props);
    assert.match(JSON.stringify(markup), /restart the server.*make dashboard-data/);
  } finally {
    h.close();
  }
});
