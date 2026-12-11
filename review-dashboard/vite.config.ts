import { createReadStream, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { dashboardDataPath } from "../scripts/dashboard-data.mjs";
import { ledgerRoot } from "../scripts/project-paths.mjs";
import { precompressDirectory } from "./scripts/precompress-dist.mjs";
import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

const project = ledgerRoot();
const buildBase = "/expenses/";
const hint = (file: string) => {
  const as = file.endsWith(".css") ? "style" : "script";
  const rel = as === "style" ? "preload" : "modulepreload";
  return { tag: "link", attrs: { rel, as, href: buildBase + file, crossorigin: true } };
};
const TYPES: Record<string, string> = {
  ".pdf": "application/pdf",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".heic": "image/heic",
  ".md": "text/plain; charset=utf-8",
  ".txt": "text/plain; charset=utf-8",
  ".csv": "text/csv; charset=utf-8",
  ".json": "application/json",
  ".xls": "application/vnd.ms-excel",
  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
};

/**
 * Serves ledger evidence during development at the same paths the build links in dist/:
 * /bills/… from ledger/Bills, and /statements/<workbook> for the bank workbooks at the ledger root.
 * Paths are resolved and checked so nothing outside those places can be read.
 */
function evidence(): Plugin {
  return {
    name: "ledger-evidence",
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const url = decodeURIComponent((request.url || "").split("?")[0]);
        let file: string | undefined;
        if (url.startsWith("/data/")) {
          const candidate = path.resolve(
            dashboardDataPath("public/data"),
            url.slice("/data/".length),
          );
          if (
            candidate.startsWith(dashboardDataPath("public/data") + path.sep) &&
            !url.split("/").some((part) => part.startsWith("."))
          )
            file = candidate;
        } else if (url === "/favicon.svg")
          file = path.resolve(import.meta.dirname, "public/favicon.svg");
        else if (url.startsWith("/bills/")) {
          const candidate = path.resolve(project, "Bills", url.slice("/bills/".length));
          if (candidate.startsWith(path.join(project, "Bills") + path.sep)) file = candidate;
        } else if (url.startsWith("/statements/")) {
          const name = url.slice("/statements/".length);
          if (/^[^/\\]+\.xlsx?$/.test(name)) file = path.join(project, name);
        }
        if (!file) return next();
        try {
          if (!statSync(file).isFile()) return next();
          response.setHeader(
            "Content-Type",
            TYPES[path.extname(file).toLowerCase()] || "application/octet-stream",
          );
          createReadStream(file).pipe(response);
        } catch {
          next();
        }
      });
    },
  };
}

function dashboardBuild(): Plugin {
  let outDir = "";
  return {
    name: "dashboard-build",
    apply: "build",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    transformIndexHtml(_html, { bundle }) {
      const dashboard = Object.values(bundle ?? {}).find(
        (item) =>
          item.type === "chunk" &&
          (item.facadeModuleId?.endsWith("/app/dashboard.tsx") ||
            Object.keys(item.modules ?? {}).some((id) => id.endsWith("/app/dashboard.tsx"))),
      );
      if (dashboard?.type !== "chunk") return;
      return [dashboard.fileName, ...(dashboard.viteMetadata?.importedCss ?? [])].map(hint);
    },
    generateBundle() {
      const version = readFileSync(new URL("../VERSION", import.meta.url), "utf8").trim();
      this.emitFile({ type: "asset", fileName: ".app-version", source: version + "\n" });
      this.emitFile({
        type: "asset",
        fileName: "favicon.svg",
        source: readFileSync(new URL("./public/favicon.svg", import.meta.url)),
      });
    },
    closeBundle(error?: Error) {
      if (error || !outDir) return;
      precompressDirectory(outDir);
    },
  };
}

export default defineConfig(({ command, isPreview }) => ({
  publicDir: false,
  define: { "import.meta.env.DASHBOARD_TODAY": JSON.stringify(process.env.DASHBOARD_TODAY || "") },
  base: command === "build" || isPreview ? buildBase : "/",
  server: {
    host: "127.0.0.1",
    proxy:
      process.env.EXPENSES_DEV === "1"
        ? { "/api/": { target: `http://127.0.0.1:${process.env.EXPENSES_PORT || "8701"}` } }
        : undefined,
    watch:
      process.env.CODEX_SANDBOX === "seatbelt"
        ? { useFsEvents: false, usePolling: true }
        : undefined,
  },
  preview: { host: "127.0.0.1" },
  plugins: [react(), evidence(), dashboardBuild()],
}));
