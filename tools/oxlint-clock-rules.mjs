// Two oxlint rules for tests, after T3 Code's: a test that reads or waits on the real clock
// passes or fails with the load of the machine. Tests outside the browser only; the browser
// suites wait on a real page, and the timing reports measure on purpose.
const READINGS = new Set([
  "Date.now",
  "performance.now",
  "process.hrtime",
  "process.hrtime.bigint",
]);
const TIMERS = new Set(["setTimeout", "setInterval"]);
const FUNCTIONS = new Set(["ArrowFunctionExpression", "FunctionExpression", "FunctionDeclaration"]);

function path(node) {
  if (node?.type === "Identifier") return node.name;
  if (node?.type !== "MemberExpression" || node.computed) return "";
  const object = path(node.object);
  return object && `${object}.${node.property.name}`;
}

const noWallClock = {
  meta: { type: "problem" },
  create(context) {
    const report = (node) =>
      context.report({
        node,
        message: "Reads the real clock in a test. Use a fixed time or the test's own clock.",
      });
    return {
      CallExpression(node) {
        if (READINGS.has(path(node.callee))) report(node);
      },
      NewExpression(node) {
        if (path(node.callee) === "Date" && !node.arguments.length) report(node);
      },
    };
  },
};

/** `new Promise((resolve) => setTimeout(resolve, 50))`: the timer is the promise's own. */
function insidePromise(node) {
  let current = node.parent;
  while (current && !FUNCTIONS.has(current.type)) current = current.parent;
  const made = current?.parent;
  return made?.type === "NewExpression" && path(made.callee) === "Promise";
}

const noRealTimeWait = {
  meta: { type: "problem" },
  create(context) {
    const imported = new Set();
    return {
      ImportDeclaration(node) {
        if (!/^(?:node:)?timers\/promises$/.test(node.source.value)) return;
        for (const specifier of node.specifiers) imported.add(specifier.local.name);
      },
      CallExpression(node) {
        const name = path(node.callee);
        const promised = imported.has(name.split(".")[0]);
        if (!promised && !(TIMERS.has(name) && insidePromise(node))) return;
        context.report({
          node,
          message: "Waits on the real clock in a test. Wait for the event, or drive a fake timer.",
        });
      },
    };
  },
};

export default {
  meta: { name: "clock" },
  rules: { "no-wall-clock-in-tests": noWallClock, "no-real-time-wait-in-tests": noRealTimeWait },
};
