import "./test-isolation.mjs";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { brotliDecompressSync, gunzipSync } from "node:zlib";
import { precompressDirectory } from "../scripts/precompress-dist.mjs";

test("precompressDirectory emits .br and .gz sidecars for compressible assets >= 256 bytes only", () => {
  const root = mkdtempSync(join(process.env.EXPENSES_TEST_TMP || "/tmp", "expense-precompress-"));
  const outside = mkdtempSync(
    join(process.env.EXPENSES_TEST_TMP || "/tmp", "expense-precompress-outside-"),
  );
  try {
    mkdirSync(join(root, "assets"), { recursive: true });
    const compressibleFiles = {
      "index.html":
        "<!doctype html><html><body>" + "dashboard shell ".repeat(40) + "</body></html>",
      "favicon.svg":
        '<svg xmlns="http://www.w3.org/2000/svg">' +
        '<path d="M0 0h10v10H0z"/>'.repeat(20) +
        "</svg>",
      "assets/app.js": "export const value = " + JSON.stringify("hello world ".repeat(40)) + ";\n",
      "assets/app.css": ".panel { background: #ffffff; color: #111111; }\n".repeat(20),
      "assets/manifest.json": JSON.stringify({
        entries: Array.from({ length: 30 }, (_, i) => ({ i, label: "entry" })),
      }),
    };
    for (const [relativePath, content] of Object.entries(compressibleFiles)) {
      writeFileSync(join(root, relativePath), content, "utf8");
    }
    // Below 256-byte threshold: should not be compressed.
    writeFileSync(join(root, "assets/tiny.js"), "export const x = 1;\n", "utf8");
    // Non-compressible extensions: should be skipped even when large.
    writeFileSync(join(root, ".app-version"), "0.3.1\n", "utf8");
    writeFileSync(join(root, "assets/image.png"), "A".repeat(1024), "utf8");
    writeFileSync(join(root, "assets/archive.json.gz"), "A".repeat(1024), "utf8");
    // Incompressible payload >= 256 bytes: sidecars must not be written if larger than raw.
    writeFileSync(join(root, "assets/random.js"), randomBytes(512));
    // Symlinked directory outside dist: must not be traversed or modified.
    writeFileSync(
      join(outside, "linked.html"),
      "<html>" + "secret ".repeat(80) + "</html>",
      "utf8",
    );
    symlinkSync(outside, join(root, "bills"));

    const summary = precompressDirectory(root);
    assert.equal(summary.brFiles, Object.keys(compressibleFiles).length);
    assert.equal(summary.gzFiles, Object.keys(compressibleFiles).length);

    for (const [relativePath, expected] of Object.entries(compressibleFiles)) {
      const fullPath = join(root, relativePath);
      const raw = readFileSync(fullPath);
      const brPath = `${fullPath}.br`;
      const gzPath = `${fullPath}.gz`;
      assert.ok(existsSync(brPath), `${relativePath}.br should exist`);
      assert.ok(existsSync(gzPath), `${relativePath}.gz should exist`);
      const brBytes = readFileSync(brPath);
      const gzBytes = readFileSync(gzPath);
      assert.ok(brBytes.length < raw.length, `${relativePath}.br must be smaller than raw`);
      assert.ok(gzBytes.length < raw.length, `${relativePath}.gz must be smaller than raw`);
      assert.equal(brotliDecompressSync(brBytes).toString("utf8"), expected);
      assert.equal(gunzipSync(gzBytes).toString("utf8"), expected);
    }

    for (const skipped of [
      "assets/tiny.js",
      ".app-version",
      "assets/image.png",
      "assets/archive.json.gz",
      "assets/random.js",
    ]) {
      assert.equal(existsSync(join(root, `${skipped}.br`)), false, `${skipped}.br must not exist`);
      assert.equal(existsSync(join(root, `${skipped}.gz`)), false, `${skipped}.gz must not exist`);
    }
    assert.equal(
      existsSync(join(outside, "linked.html.br")),
      false,
      "Symlinks must not be followed",
    );
    assert.equal(
      existsSync(join(outside, "linked.html.gz")),
      false,
      "Symlinks must not be followed",
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
    rmSync(outside, { recursive: true, force: true });
  }
});
