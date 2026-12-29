import { copyFile, mkdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { precompressFile } from "./precompress-dist.mjs";

const dist = fileURLToPath(new URL("../dist/", import.meta.url));
const views = [
  "explorer",
  "atlas",
  "journal",
  "forecast",
  "review",
  "account-summary",
  "add",
  "queue",
  "trash",
  "drafts",
  "statements",
];

// Give each view a directory index.
await Promise.all(
  views.map(async (view) => {
    const directory = path.join(dist, view);
    const indexPath = path.join(directory, "index.html");
    await mkdir(directory, { recursive: true });
    await copyFile(path.join(dist, "index.html"), indexPath);
    precompressFile(indexPath);
  }),
);
console.log(`Created static entry pages for ${views.join(", ")}.`);
