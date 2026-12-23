// Data-specific regression suites explicitly choose their fictional persona.
import { sourceApplication, temporaryDirectory } from "./test-isolation.mjs";
import { buildData } from "./build-data.mjs";
import { execFileSync } from "node:child_process";
import { cp } from "node:fs/promises";
import { join } from "node:path";

export async function personaData(name) {
  const root = join(await temporaryDirectory("persona-"), "ledger");
  await cp(join(sourceApplication, "fixtures/ledgers", name), root, { recursive: true });
  execFileSync(
    join(sourceApplication, "review-dashboard/server/.venv/bin/python"),
    [join(sourceApplication, "scripts/ledger/generate_ledger.py")],
    { env: { ...process.env, LEDGER_DIR: root }, stdio: "pipe" },
  );
  return { ...(await buildData(root)), root };
}
