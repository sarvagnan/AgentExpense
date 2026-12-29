import { readdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { brotliCompressSync, constants, gzipSync } from "node:zlib";

export const COMPRESSIBLE_EXTENSIONS = new Set([".js", ".css", ".html", ".svg", ".json"]);
export const MIN_COMPRESS_BYTES = 256;

/**
 * Emit `.br` (quality 11) and `.gz` (level 9) sidecars for a single build file
 * when it has a compressible extension, is at least 256 bytes, and compresses smaller.
 * @param {string} filePath
 */
export function precompressFile(filePath) {
  if (!COMPRESSIBLE_EXTENSIONS.has(path.extname(filePath).toLowerCase())) return;
  const raw = readFileSync(filePath);
  if (raw.length < MIN_COMPRESS_BYTES) return;
  const br = brotliCompressSync(raw, {
    params: {
      [constants.BROTLI_PARAM_QUALITY]: 11,
      [constants.BROTLI_PARAM_SIZE_HINT]: raw.length,
    },
  });
  const gz = gzipSync(raw, { level: 9 });
  if (br.length < raw.length) writeFileSync(`${filePath}.br`, br);
  if (gz.length < raw.length) writeFileSync(`${filePath}.gz`, gz);
}

/**
 * Recursively pre-compress build outputs under `rootDir`, skipping symlinks.
 * @param {string} rootDir
 */
export function precompressDirectory(rootDir) {
  for (const entry of readdirSync(rootDir, { withFileTypes: true })) {
    const fullPath = path.join(rootDir, entry.name);
    if (entry.isDirectory()) precompressDirectory(fullPath);
    else if (entry.isFile()) precompressFile(fullPath);
  }
}
