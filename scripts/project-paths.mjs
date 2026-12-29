import path from "node:path";
import { fileURLToPath } from "node:url";
import os from "node:os";

export const applicationRoot = fileURLToPath(new URL("../", import.meta.url));

export function expandHome(value) {
  if (value === "~") return os.homedir();
  return value?.startsWith("~/") ? path.join(os.homedir(), value.slice(2)) : value;
}

// Relative overrides are relative to the caller's working directory, as in Python.
export function ledgerRoot() {
  const configured = process.env.LEDGER_DIR;
  return configured ? path.resolve(expandHome(configured)) : path.join(applicationRoot, "ledger");
}
