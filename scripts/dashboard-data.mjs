import path from "node:path";
import { applicationRoot, expandHome } from "./project-paths.mjs";

export function dashboardDataRoot() {
  const configured = process.env.DASHBOARD_DATA_DIR;
  return configured
    ? path.resolve(
        process.env.npm_lifecycle_event ? process.env.INIT_CWD || process.cwd() : process.cwd(),
        expandHome(configured),
      )
    : path.join(applicationRoot, "review-dashboard");
}
export const dashboardDataPath = (...parts) => path.join(dashboardDataRoot(), ...parts);
